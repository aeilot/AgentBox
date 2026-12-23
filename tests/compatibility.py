"""Migrate selected upstream examples after verifying their exact contents."""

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
}


def selected(folder, example):
    import ast

    file = folder / (example + ".py")
    source = file.read_bytes()
    if hashlib.sha256(source).hexdigest() != SOURCES[example]:
        raise ValueError("BoxLite example differs from the pinned source")
    # Bind the Group explicitly. Adapt only the documented imports and cwd.
    text = source.decode().replace(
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
            images={"python:alpine": host.digest},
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
        assert not await group.agents() and host.inspect()["destroyed"] == 20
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
