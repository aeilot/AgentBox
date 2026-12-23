"""Offline upgrade and rollback with a real 0.2 schema, artifact and spent lease."""

import asyncio
import copy
import subprocess
from pathlib import Path

from harness import Client, Group, Host, options
from lifecycle import expect, project
from policies import operator
from recovery import backup


def arguments(parser):
    parser.add_argument(
        "--previous-daemon",
        type=Path,
        required=True,
        help="0.2 agentboxd built from 2ccd422 with the v4 guest protocol",
    )


def version(daemon):
    return subprocess.check_output([daemon, "--version"], text=True).strip().split()[-1]


async def exercise(args):
    if version(args.previous_daemon) != "0.2.0" or not version(args.daemon).startswith("1."):
        raise ValueError("expected 0.2.0 and 1.x executables")
    old = copy.copy(args)
    old.daemon = args.previous_daemon
    with Host(old, slots=1, pool=False) as host:
        group = await project(host, "owner", allow=False)
        await group.put("data", b"preserved", request_id="stored")
        agent = await group.spawn("worker", image=host.digest, request_id="old-lease")
        assert (await agent.run(["printf", "complete"])).stdout == b"complete"
        await agent.stop()
        assert (await group.wait_reclaimed("old-lease")).destroyed == 1
        original = (await group.stats())["usage"]
        operator(host, "pool-pause")
        host.proc.terminate()
        assert host.proc.wait(timeout=30) == 0
        saved = host.root / "before.sqlite"
        result = backup("save", "--state-dir", host.db, "--out", saved)
        assert result["schema"] == 2
        host.verify_history(host.inspect(), empty=True)
        host.args[0] = host.daemon = args.daemon
        host.start()
        upgraded = await Group.open(group.id, client=host.client("owner"))
        assert (await upgraded.artifacts())[0].bytes == 9
        assert await upgraded.get("data") == b"preserved"
        assert host.inspect()["artifact_bytes"] == 9
        assert host.pool_status()["paused"]
        usage = (await upgraded.stats())["usage"]
        assert usage.pop("artifact_count") == 1 and usage == original
        spent = await upgraded.spawn("worker", image=host.digest, request_id="old-lease")
        assert spent.id == agent.id
        await expect("StaleLease", spent.exec(["id"]))
        await expect("Conflict", upgraded.put("data", b"overwritten", request_id="stored"))
        assert await upgraded.remove("data")
        await upgraded.put("data", b"newer")
        async with upgraded.lease("worker", image=host.digest) as fresh:
            assert fresh.id != agent.id
            assert (await fresh.run(["printf", "new"])).stdout == b"new"
        after = host.inspect()
        assert after["created"] == after["destroyed"] == 2 and after["artifact_bytes"] == 5
        host.verify_history(after, empty=True)
        host.proc.terminate()
        assert host.proc.wait(timeout=30) == 0
        # The previous binary must refuse the migrated ledger without writing into it.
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
            previous = Client(restored.socket, (host.root / "owner").read_text().strip())
            await expect("PermissionDenied", previous.info())
            rollback = await Group.open(group.id, client=replacement)
            assert await rollback.get("data") == b"preserved"
            assert not await rollback.agents()
            assert (await rollback.stats())["usage"] == original
            assert restored.pool_status()["paused"]
            assert restored.inspect()["created"] == 1
            restored.verify_history(restored.inspect(), empty=True)
            assert host.inspect()["artifact_bytes"] == 5
    print("PASS  schema 2 to 3, preserved usage, no replay, rollback to separately restored 0.2")


if __name__ == "__main__":
    asyncio.run(exercise(options(arguments)))
