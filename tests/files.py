"""W2. Round-trip a project through an isolated guest. Never mount a host path."""

import asyncio
import hashlib
import subprocess
import sys

from harness import Host, options
from lifecycle import expect, project


async def exercise(host, args):
    from agentbox import tree

    group = await project(host, "copy", allow=False)
    source = host.root / "original"
    source.mkdir()
    binary = bytes(range(256)) * 4096
    (source / "二进制").write_bytes(binary)
    (source / "hello.txt").write_text("old")
    (source / "zero").touch()
    (source / "empty").mkdir()
    (source / "hello.txt").chmod(0o700)
    destination = host.root / "output"
    destination.mkdir()
    async with group.lease("files", image=host.digest) as agent:
        await agent.copy_in(source, "/workspace/app", request_id="import")
        await expect("OutcomeUnknown", agent.copy_in(source, "/workspace/app", request_id="import"))
        assert (
            await agent.run(
                [
                    "python3",
                    "-c",
                    "from pathlib import Path; assert Path('hello.txt').read_text() == 'old'; "
                    "Path('hello.txt').write_text('updated'); Path('new').write_bytes(b'\\x00')",
                ],
                cwd="/workspace/app",
            )
        ).code == 0
        await agent.copy_out("/workspace/app", destination)
        copied = destination / "app"
        assert (copied / "hello.txt").read_text() == "updated"
        assert (copied / "hello.txt").stat().st_mode & 0o777 == 0o700
        assert (copied / "二进制").read_bytes() == binary
        assert (copied / "new").read_bytes() == b"\0"
        assert (copied / "zero").read_bytes() == b"" and (copied / "empty").is_dir()
        assert (source / "hello.txt").read_text() == "old"
        await agent.copy_out("/workspace/app/zero", destination / "single")
        assert (destination / "single").read_bytes() == b""
        try:
            await agent.copy_out("/workspace/app", destination)
        except FileExistsError:
            pass
        else:
            raise AssertionError("existing output was replaced")
        await expect("Conflict", agent.copy_in(source / "zero", "/workspace/app"))
        await expect("InvalidInput", agent.copy_in(source / "zero", "/tmp/zero"))
        await expect("NotFound", agent.copy_out("/workspace/missing", destination))
        await agent.run(["ln", "-s", "/tmp", "link"])
        await expect("InvalidInput", agent.copy_out("/workspace/link", destination))
        assert not (destination / "link").exists()

        data = tree.pack(source)
        partial = await agent.exec(
            [
                "/usr/bin/python3",
                "-IBS",
                "/agentbox/tree.py",
                "put",
                "/workspace/partial",
                hashlib.sha256(data).hexdigest(),
            ]
        )
        await partial.write(data[:65536])
        assert await partial.cancel() == -9
        assert (await agent.run(["sh", "-c", "test ! -e partial"])).code == 0

        # Consume tmpfs space without exceeding the per-file size rlimit.
        filled = await agent.run(
            [
                "python3",
                "-c",
                "import errno\ntry:\n for i in range(3):\n  with open(str(i),'wb') as f:\n"
                "   for _ in range(64): f.write(bytes(1<<20))\n"
                "except OSError as e: assert e.errno == errno.ENOSPC\nelse: raise AssertionError()",
            ]
        )
        assert filled.code == 0, filled
        await expect("StorageCapacityExceeded", agent.copy_in(source, "/workspace/full"))
        assert (await agent.run(["sh", "-c", "test ! -e full && rm -f 0 1 2"])).code == 0
        await agent.copy_in(source, "/workspace/ok")
        assert (await agent.run(["cat", "ok/hello.txt"])).stdout == b"old"
    assert not await group.artifacts()
    await group.delete()
    flags = ["--allow-dev"] if args.dev else []
    proc = await asyncio.to_thread(
        subprocess.run,
        [
            sys.executable,
            "-m",
            "agentbox",
            "run",
            *flags,
            "--copy-in",
            source,
            "/workspace/app",
            "--copy-out",
            "/workspace/app/hello.txt",
            destination,
            "--cwd",
            "/workspace/app",
            "--",
            "sh",
            "-c",
            "echo new > hello.txt; exit 15",
        ],
        env=host.env("copy"),
        capture_output=True,
        timeout=90,
    )
    assert proc.returncode == 15, proc.stderr
    assert (destination / "hello.txt").read_bytes() == b"new\n"
    assert (source / "hello.txt").read_text() == "old"
    host.verify_history(host.inspect(), empty=True)
    print("PASS  W2 SDK and CLI binary trees, conflict, cancellation, tmpfs full and retry")


if __name__ == "__main__":
    args = options()
    with Host(args, slots=1, pool=False) as host:
        asyncio.run(exercise(host, args))
