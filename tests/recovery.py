"""Restore a cleanly drained test ledger into a new service with fresh credentials."""

import asyncio
import sqlite3
from contextlib import closing

from faults import eventually
from harness import Client, Group, Host, options
from lifecycle import expect, isolation, project, rows
from policies import operator


def offline_copy(source, target):
    # Both paths belong to this test. Do not transplant sockets, live slots,
    # credentials or sidecars. The new operator applies a fresh admission fence.
    assert source.proc.poll() == 0 and not source.pool_status()["writer_locked"]
    assert source.inspect()["slots"] == 0 and not list((source.db / "slots").iterdir())
    uri = (source.db / "ledger.sqlite").as_uri() + "?mode=ro"
    path = target.db / "ledger.sqlite"
    path.touch(mode=0o600, exist_ok=False)
    with closing(sqlite3.connect(uri, uri=True)) as original, closing(sqlite3.connect(path)) as db:
        original.backup(db)
        assert db.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        assert not db.execute("PRAGMA foreign_key_check").fetchall()


async def exercise(args):
    with Host(args, slots=1, pool=False, target=1) as source:
        group = await project(source, "owner")
        await group.put("note", b"before", request_id="store")
        original = await group.spawn(
            "worker", image=source.digest, reuse="fresh", warm="required", request_id="before"
        )
        await isolation([original], True)
        operator(source, "pool-drain")
        await original.stop()
        assert (await group.wait_reclaimed("before")).destroyed == 1
        totals = (await group.stats())["usage"]
        source.proc.terminate()
        assert await asyncio.to_thread(source.proc.wait, 30) == 0

        target = Host(args, slots=1, pool=False, target=1)
        replacement = target.provision("new", principal="owner")
        other = target.provision("different")
        operator(target, "pool-drain")
        offline_copy(source, target)
        with target:
            denied = Client(target.socket, (source.root / "owner").read_text().strip())
            await expect("PermissionDenied", denied.info())
            await expect("NotFound", Group.open(group.id, client=other))
            current = await Group.open(group.id, client=replacement)
            assert await current.get("note") == b"before"
            assert not await current.agents()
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
