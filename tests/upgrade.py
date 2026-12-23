"""Offline upgrade and rollback with a real 0.2 or 1.0 ledger, artifact and spent lease."""

import asyncio
import copy
import subprocess
from pathlib import Path

from harness import ROOT, Client, Group, Host, options
from lifecycle import expect, project
from policies import operator
from recovery import backup


def arguments(parser):
    parser.add_argument("--previous-image-dir", type=Path, required=True, help="v4 guest image")
    parser.add_argument("--previous-sdk", type=Path, help="Python path containing v1.0 agentbox")
    parser.add_argument(
        "--previous-daemon",
        type=Path,
        required=True,
        help="0.2 or 1.0 agentboxd with the v4 guest protocol",
    )


def version(daemon):
    return subprocess.check_output([daemon, "--version"], text=True).strip().split()[-1]


async def exercise(args):
    previous = version(args.previous_daemon)
    if previous not in {"0.2.0", "1.0.0"} or not version(args.daemon).startswith("1.1."):
        raise ValueError("expected 0.2.0 or 1.0.0 and a 1.1.x executable")
    old = copy.copy(args)
    old.daemon = args.previous_daemon
    old.image_dir = args.previous_image_dir
    with Host(old, slots=1, pool=False) as host:
        group = await project(host, "owner", allow=False)
        await group.put("data", b"preserved", request_id="stored")
        agent = await group.spawn("worker", image=host.digest, request_id="old-lease")
        old_digest = host.digest
        await expect("Unsupported", agent.run(["id"], cwd="/workspace"))
        assert (await agent.run(["printf", "complete"])).stdout == b"complete"
        await agent.stop()
        assert (await group.wait_reclaimed("old-lease")).destroyed == 1
        original = (await group.stats())["usage"]
        operator(host, "pool-pause")
        host.proc.terminate()
        assert host.proc.wait(timeout=30) == 0
        saved = host.root / "before.sqlite"
        result = backup("save", "--state-dir", host.db, "--out", saved)
        assert result["schema"] == (2 if previous == "0.2.0" else 3)
        host.verify_history(host.inspect(), empty=True)
        host.args[0] = host.daemon = args.daemon
        host.image_dir = args.image_dir or ROOT / ".build" / args.arch
        host.digest = (host.image_dir / "digest").read_text().strip()
        host.args[host.args.index("--image-dir") + 1] = host.image_dir
        host.args[host.args.index("--image-digest") + 1] = host.digest
        host.start()
        upgraded = await Group.open(group.id, client=host.client("owner"))
        assert (await upgraded.artifacts())[0].bytes == 9
        assert await upgraded.get("data") == b"preserved"
        assert host.inspect()["artifact_bytes"] == 9
        assert host.pool_status()["paused"]
        usage = (await upgraded.stats())["usage"]
        if previous == "0.2.0":
            assert usage.pop("artifact_count") == 1
        assert usage == original
        await expect(
            "IsolationUnavailable",
            upgraded.spawn("worker", image=old_digest, request_id="old-lease"),
        )
        await expect(
            "Conflict", upgraded.spawn("worker", image=host.digest, request_id="old-lease")
        )
        await expect("StaleLease", agent.exec(["id"]))
        await expect("Conflict", upgraded.put("data", b"overwritten", request_id="stored"))
        assert await upgraded.remove("data")
        await upgraded.put("data", b"newer")
        async with upgraded.lease("worker", image=host.digest) as fresh:
            assert fresh.id != agent.id
            assert (await fresh.run(["printf", "new"], cwd="/workspace")).stdout == b"new"
            if args.previous_sdk:
                legacy = """
import asyncio, sys, agentbox
assert agentbox.__version__ == "1.0.0"
async def main():
    group = await agentbox.Group.open(sys.argv[1])
    agent = await group.agent(sys.argv[2])
    result = await agent.run(["pwd"])
    assert result.code == 0 and result.stdout == b"/workspace\\n"
asyncio.run(main())
"""
                await asyncio.to_thread(
                    subprocess.run,
                    ["python3", "-c", legacy, group.id, fresh.id],
                    env=host.env("owner") | {"PYTHONPATH": str(args.previous_sdk)},
                    check=True,
                    timeout=15,
                )
        after = host.inspect()
        assert after["created"] == after["destroyed"] == 2 and after["artifact_bytes"] == 5
        host.verify_history(after, empty=True)
        host.proc.terminate()
        assert host.proc.wait(timeout=30) == 0
        if previous == "0.2.0":
            # On a schema change the previous binary must refuse the new ledger.
            rejected = await asyncio.to_thread(
                subprocess.run, [old.daemon, *host.args[1:]], capture_output=True, timeout=20
            )
            assert rejected.returncode != 0 and b"unsupported ledger version 3" in rejected.stderr
        assert host.inspect()["artifact_bytes"] == 5
        restored = Host(old, slots=1, pool=False)
        backup(
            "restore", "--state-dir", restored.db, "--backup", saved, "--sha256", result["sha256"]
        )
        replacement = restored.provision("replacement", allow=False, principal="owner")
        with restored:
            revoked = Client(restored.socket, (host.root / "owner").read_text().strip())
            await expect("PermissionDenied", revoked.info())
            rollback = await Group.open(group.id, client=replacement)
            assert await rollback.get("data") == b"preserved"
            assert not await rollback.agents()
            assert (await rollback.stats())["usage"] == original
            assert restored.pool_status()["paused"]
            assert restored.inspect()["created"] == 1
            restored.verify_history(restored.inspect(), empty=True)
            assert host.inspect()["artifact_bytes"] == 5
    print(f"PASS  {previous} upgrade, preserved usage, no replay, rollback in separate state")


if __name__ == "__main__":
    asyncio.run(exercise(options(arguments)))
