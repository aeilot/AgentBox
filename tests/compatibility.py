"""Migrate selected upstream examples after verifying their exact contents."""

import ast
import asyncio
import hashlib
import inspect
import io
import re
from contextlib import redirect_stdout
from pathlib import Path

from harness import ROOT, Host, options
from lifecycle import expect, project
from wheels import PINS

# isort: split
from agentbox import Wheelhouse, compat, sync

# BoxLite v0.17.4, a5002debdb2d0a0ac82a0cb8117b24aef0128225.
# Source remains external and retains its upstream Apache-2.0 license.
SOURCES = {
    "run_simplebox": "a312a1e9e347649ee620a60c33258aa9dada7e43c08de8ec46dabd22cc3e8808",
    "run_simplebox_sync": "6642ffee5119f9c8c11890a2146c035ac5fb07e492cfca47efcb8f7063cbe294",
    "run_codebox": "1c4f67d39e2b8d55852d50e60d205b5ea8cc49c3b427526c825b4d3e5b2f36be",
    "run_codebox_sync": "389049d5b8ba67fd0dcb69b1afce5191a70d8a79087f57170591c61246d7a45e",
    "copy_files": "3e279815552fd83984094f71329d06245163e3bda4a4159a2caf71c4f1f5df42",
    "list_boxes": "48ff5851da40023905761fba23d602217ca4e64d55265565c620f9cfd8bb0aa5",
}


def pinned(file):
    source = file.read_bytes()
    if hashlib.sha256(source).hexdigest() != SOURCES[file.stem]:
        raise ValueError("BoxLite example differs from the pinned source")
    return source.decode()


def selected(folder, example):
    file = folder / (example + ".py")
    # Bind the Group explicitly. Adapt only the documented imports and cwd.
    text = pinned(file).replace(
        "from boxlite.sync_api import SyncBoxlite", "from agentbox.compat import SyncBoxlite"
    )
    text = text.replace('working_dir="/tmp"', 'working_dir="/workspace"')
    parsed = ast.parse(text)
    code = example.startswith("run_codebox")
    names = (
        ["example_basic", "example_data_processing"]
        if code
        else [
            "example_basic",
            "example_stdout_stderr",
            "example_environment",
            "example_working_directory",
            "example_error_handling",
            "example_reuse_existing",
            "example_pipeline",
        ]
    )
    parsed.body = [
        fn
        for fn in parsed.body
        if isinstance(fn, (ast.AsyncFunctionDef, ast.FunctionDef))
        and fn.name in [*names, "supports_reuse_existing"]
    ]
    namespace = {"boxlite": compat, "inspect": inspect}
    exec(compile(parsed, str(file), "exec"), namespace)
    return [namespace[name] for name in names]


def low_level(file, fixture, *names):
    text = pinned(file)
    # Run inside this test's fresh directory. There is no existing output to remove.
    text = text.replace(
        "    if out_dir.exists():\n        import shutil\n        shutil.rmtree(out_dir)\n", ""
    )
    text = re.sub(r'Path\("/tmp/(boxlite_[^"]+)"\)', r'(fixture / "\1")', text)
    text = text.replace('"/app"', '"/workspace/app"').replace(
        "CopyOptions()", "CopyOptions(overwrite=False)"
    )
    parsed = ast.parse(text)
    parsed.body = [
        fn for fn in parsed.body if isinstance(fn, ast.AsyncFunctionDef) and fn.name in names
    ]
    if any(token in ast.unparse(parsed) for token in ("rmtree", "/tmp/boxlite_")):
        raise ValueError("unexpected host filesystem operation")
    namespace = dict(
        boxlite=compat,
        Boxlite=compat.Boxlite,
        BoxOptions=compat.BoxOptions,
        SimpleBox=compat.SimpleBox,
        CopyOptions=compat.CopyOptions,
        fixture=fixture,
    )
    exec(compile(parsed, str(file), "exec"), namespace)
    return [namespace[name] for name in names]


async def native_examples(host, group, folder, config):
    fixture = host.root / "copy"
    fixture.mkdir()
    copies = low_level(
        folder.parent / "02_features/copy_files.py",
        fixture,
        "example_copy_in_out",
        "example_file_to_file_copy",
    )
    (listing,) = low_level(folder / "list_boxes.py", fixture, "main")
    async with compat.Boxlite(group, **config) as runtime:
        assert runtime is compat.Boxlite.default()
        with redirect_stdout(io.StringIO()) as buf:
            for example in copies:
                await example()
        assert (fixture / "boxlite_py_copy_out/app/hello.txt").read_bytes() == b"hello from host\n"
        for marker in (
            "exit code: 0",
            "is regular file: yes",
            '/workspace/renamed.py: print("hello from original.py")',
            "/workspace/scripts/original.py",
            "/workspace/libs/original.py",
        ):
            assert marker in buf.getvalue(), (marker, buf.getvalue())
        assert not await runtime.list_info() and host.inspect()["destroyed"] == 20
        await expect("IsolationUnavailable", runtime.create(compat.BoxOptions(image="unmapped")))
        box = await runtime.create(compat.BoxOptions(image="alpine:latest"), name="live")
        await box.start()
        async with compat.Boxlite(group, **config) as other:
            assert not await other.list_info()
        (info,) = await runtime.list_info()
        assert (info.id, info.name, info.image, info.cpus, info.memory_mib) == (
            box.id,
            "live",
            host.digest,
            1,
            512,
        )
        assert info.state.pid is None and info.state.status == "running"
        with redirect_stdout(io.StringIO()) as buf:
            await listing()
        assert "Total: 1 box(es)" in buf.getvalue() and box.id[:12] in buf.getvalue()

        await expect("Unsupported", box.exec("true", tty=True))
        await expect("IsolationUnavailable", box.exec("true", user="root"))
        proc = await box.exec("sh", args=["-c", "cat; echo err >&2; exit 7"])
        stdin, stdout, stderr = proc.stdin(), proc.stdout(), proc.stderr()
        assert proc.id() and not await stdin.is_closed()
        await stdin.send_input(b"\x00raw\xff")
        await stdin.close()
        assert await stdin.is_closed()
        assert (await proc.wait()).exit_code == 7 and (await proc.wait()).exit_code == 7
        assert b"".join([chunk async for chunk in stdout]) == b"\x00raw\xff"
        assert b"".join([chunk async for chunk in stderr]) == b"err\n"
        assert (await box.exec_sync("pwd")).stdout == "/workspace\n"
        proc = await box.exec("sleep", args=["10"])
        await proc.kill()
        assert (await proc.wait()).exit_code == -9
        await box.stop()
        with redirect_stdout(io.StringIO()) as buf:
            await listing()
        assert "No boxes found." in buf.getvalue()
    assert host.inspect()["destroyed"] == 21
    print("PASS  two upstream copy cases, scoped listing, binary streams and cancellation")


def check_output(text):
    for expected in (
        "to stdout",
        "to stderr",
        "FOO=bar",
        "BAZ=qux",
        "/workspace",
        "PROJECT=data-pipeline",
        "exit code: 1",
        "created=True",
        "created=False",
        "Marker file from reused box: hello",
        "Total: 20",
        "Mem:",
        "fib(9) = 34",
        "bob: $400",
        "Average: $170.00",
    ):
        assert expected in text, (expected, text[-850:])
    handles = re.findall("id=([0-9a-f]{32}), created=", text)
    assert len(handles) == 2 and handles[0] == handles[1]


def sync_examples(host, gid, folder, config):
    with sync.Client(host.socket, (host.root / "developer").read_text().strip()) as client:
        group = client.open(gid)
        with compat.SyncBoxlite(group, **config), redirect_stdout(io.StringIO()) as buf:
            for example in ("run_simplebox_sync", "run_codebox_sync"):
                for function in selected(folder, example):
                    function()
        check_output(buf.getvalue())


async def exercise(args):
    with Host(args, slots=1, pool=False) as host:
        group = await project(host, "developer", allow=False)
        config = dict(
            images={"python:alpine": host.digest, "alpine:latest": host.digest},
            allow_dev=args.dev,
            wheelhouse=Wheelhouse(ROOT / ".build/wheelhouse", PINS),
        )
        async with compat.Boxlite(group, **config):
            with redirect_stdout(io.StringIO()) as buf:
                for example in ("run_simplebox", "run_codebox"):
                    for function in selected(args.examples, example):
                        await function()
        check_output(buf.getvalue())
        assert host.inspect()["destroyed"] == 9
        print("PASS  all seven async SimpleBox scenarios and two offline CodeBox scenarios")

        await asyncio.to_thread(sync_examples, host, group.id, args.examples, config)
        assert host.inspect()["destroyed"] == 18
        print("PASS  same upstream scenarios through the blocking adapter")
        await native_examples(host, group, args.examples, config)
        async with compat.Boxlite(group, **config) as runtime:
            await expect("IsolationUnavailable", compat.SimpleBox("unmapped").start())
            async with compat.CodeBox(name="one", reuse_existing=True) as app:
                await expect(
                    "Conflict",
                    compat.SimpleBox(name="one", reuse_existing=True, env={"NEW": "1"}).start(),
                )
                await expect("IsolationUnavailable", app.exec("true", user="root"))
                result = await app.exec(
                    "python3",
                    "-c",
                    "import sys;print('a'*2000);print('z',file=sys.stderr)",
                    sync=True,
                    max_output_bytes=1024,
                )
                assert (
                    result.stdout_truncated
                    and not result.stderr_truncated
                    and len(result.stdout) == 1024
                )
                assert result.stderr == "z\n"
                assert (await app.exec("sleep", "2", timeout=0.15)).exit_code == -9
                file = host.root / "script.py"
                file.write_text("print('ok')")
                assert await app.run_script(file) == "ok\n"
                await app.copy_in(file, "/workspace/script.py")
                await expect("Conflict", app.copy_in(file, "/workspace/script.py"))
                await app.copy_out("/workspace/script.py", host.root / "recovered.py")
                assert file.read_bytes() == (host.root / "recovered.py").read_bytes()
                await app.install_package("idna")
                assert await app.run("import idna;print(idna.__version__)") == "3.11\n"
            orphan = await compat.SimpleBox(runtime=runtime).start()
            assert orphan.created
        try:
            await orphan.exec("true")
            raise AssertionError("unexpected open runtime")
        except RuntimeError:
            pass
        assert not await group.agents() and host.inspect()["destroyed"] == 23
        await group.delete()
        host.verify_history(host.inspect(), empty=True)
        print(
            "PASS  explicit mappings, mismatched reuse, bounded capture, cancellation, files and cleanup"
        )


def arguments(parser):
    parser.add_argument(
        "--examples",
        type=Path,
        default=ROOT / ".build/boxlite-v0.17.4/examples/python/01_getting_started",
    )


if __name__ == "__main__":
    asyncio.run(exercise(options(arguments)))
