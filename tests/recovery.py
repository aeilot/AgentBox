"""Restore a cleanly drained test ledger into a new service with fresh credentials."""

import asyncio
import json
import subprocess
import sys

from faults import eventually
from harness import ROOT, Client, Group, Host, options
from lifecycle import expect, isolation, project, rows
from policies import operator

# isort: split
from agentbox import WorkspaceArchive


def backup(*args, success=True):
    result = subprocess.run(
        [sys.executable, "-I", ROOT / "tools/backup_ledger.py", *args],
        capture_output=True,
        timeout=20,
    )
    if not success:
        assert result.returncode == 2 and b"Traceback" not in result.stderr
        return result.stderr
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


async def exercise(args):
    with Host(args, slots=1, pool=False, target=1) as source:
        group = await project(source, "owner")
        await group.put("note", b"before", request_id="store")
        data = source.root / "cached"
        data.mkdir()
        (data / "file").write_bytes(b"before")
        tree = WorkspaceArchive.pack(data)
        base = await (await group.create_volume("cache")).publish(tree)
        sealed = await base.fork("saved", sealed=True)
        original = await group.spawn(
            "worker", image=source.digest, reuse="fresh", warm="required", request_id="before"
        )
        await isolation([original], True)
        operator(source, "pool-drain")
        await original.stop()
        assert (await group.wait_reclaimed("before")).destroyed == 1
        totals = (await group.stats())["usage"]
        archive = source.root / "backup.sqlite"
        save = ["save", "--state-dir", source.db, "--out", archive]
        assert b"stop agentboxd" in backup(*save, success=False)
        assert not archive.exists()
        source.proc.terminate()
        assert await asyncio.to_thread(source.proc.wait, 30) == 0

        target = Host(args, slots=1, pool=False, target=1)
        report = backup(*save)
        assert report["schema"] == 7 and archive.stat().st_mode & 0o777 == 0o600
        backup(*save, success=False)
        restore = ["restore", "--backup", archive, "--state-dir", target.db, "--sha256"]
        assert b"digest mismatch" in backup(*restore, "0" * 64, success=False)
        assert not target.db.exists()
        assert backup(*restore, report["sha256"])["pool_paused"]
        backup(*restore, report["sha256"], success=False)
        replacement = target.provision("new", principal="owner")
        other = target.provision("different")
        with target:
            denied = Client(target.socket, (source.root / "owner").read_text().strip())
            await expect("PermissionDenied", denied.info())
            await expect("NotFound", Group.open(group.id, client=other))
            current = await Group.open(group.id, client=replacement)
            assert await current.get("note") == b"before"
            assert not await current.agents()
            snapshot = await current.open_volume(sealed.id)
            assert snapshot.sealed and await snapshot.download() == tree
            assert (await current.stats())["volumes"]["stored_bytes"] == len(tree.data)
            assert (await current.stats())["usage"] == totals
            assert (await current.wait_reclaimed("before")).destroyed == 1
            await expect("Conflict", current.put("note", b"changed", request_id="store"))
            await expect("PermissionDenied", current.prewarm(count=1, **target.profile))
            assert not target.inspect()["slots"]
            operator(target, "pool-resume")
            spec = dict(image=target.digest, reuse="fresh", warm="required")
            old = await current.spawn("worker", request_id="before", **spec)
            assert old.id == original.id
            await expect("StaleLease", old.exec(["id"]))
            assert len(rows(target, "bind")) == 1
            fresh = await current.spawn("worker", request_id="after", **spec)
            assert fresh.id != original.id
            await isolation([fresh], False)
            operator(target, "pool-drain")
            await fresh.stop()
            assert (await current.wait_reclaimed("after")).destroyed == 1
            await current.delete()
            await eventually(lambda: not target.inspect()["slots"])
            report = target.inspect()
            assert report["created"] == report["destroyed"] == 2
            assert len(rows(target, "bind")) == len(rows(target, "exec")) == 2
            assert report["reserved_mib"] == 0
            if not args.dev:
                assert report["settled_cpu_us"]["unknown_intervals"] == 0
    print("PASS  offline ledger restore, credential rotation, stale receipt and zero replay")


if __name__ == "__main__":
    asyncio.run(exercise(options()))
