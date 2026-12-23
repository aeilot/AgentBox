"""Named volumes, Group-scoped accounting, sealed forks and lease-checked saves."""

import asyncio
import json
import random

from archives import finish
from harness import Host, options
from lifecycle import expect, project, rows
from policies import metrics, operator
from workspaces import cli

# isort: split
from agentbox import AgentBoxError, Volume, WorkspaceArchive
from agentbox.transport import close


async def begin(head, archive, *, client=None, agent=None):
    request = dict(
        op="volume",
        group=head.group.id,
        action=dict(
            kind="publish",
            volume=head.id,
            version=head.version,
            agent=agent,
            bytes=len(archive.data),
            sha256=archive.sha256,
        ),
    )
    ready, reader, writer = await (client or head.group._client)._begin(request, "pending")
    assert ready == {"ready": len(archive.data)}
    return reader, writer


async def exercise(args):
    host = Host(args, slots=1, pool=False)
    host.args += ["--volume-budget-mib", "1"]
    with host:
        red = await project(host, "developer", allow=False)
        blue = await project(host, "other", allow=False)
        directory = host.root / "project"
        directory.mkdir()
        path = directory / "cache"
        rng = random.Random(739)
        data = rng.randbytes(400 << 10)
        path.write_bytes(data)
        tree = WorkspaceArchive.pack(directory)
        size = len(tree.data)
        empty = await red.create_volume("cache", request_id="first")
        assert empty == await red.create_volume("cache", request_id="first")
        await expect("Conflict", red.create_volume("cache"))
        await expect("Conflict", empty.fork("premature"))
        await expect("NotFound", empty.download())
        root = await empty.publish(tree, request_id="initialize")
        assert await empty.publish(tree, request_id="initialize") == root
        await expect("Conflict", empty.publish(tree))
        await expect("Conflict", empty.delete())
        await expect("NotFound", blue.open_volume(root.id))
        other = await (await blue.create_volume("cache")).publish(tree)
        assert host.inspect()["volumes"]["stored_bytes"] == 2 * size
        sealed = await root.fork("pinned", sealed=True)
        branch = await sealed.fork("branch")
        assert sealed.sealed and not branch.sealed
        assert sealed.version == branch.version == 1
        assert (await red.stats())["volumes"] == dict(
            count=3, stored_bytes=size, logical_bytes=3 * size
        )
        assert await red.volumes() == [branch, root, sealed]
        totals = metrics(host)
        assert totals["agentbox_host_volumes"] == 4
        assert totals["agentbox_host_volume_logical_bytes"] == 4 * size
        assert totals["agentbox_host_volume_stored_bytes"] == 2 * size
        assert totals["agentbox_host_volume_budget_bytes"] == 1 << 20
        path.write_bytes(data[:-1] + bytes([data[-1] ^ 1]))
        changed = WorkspaceArchive.pack(directory)
        await expect("Conflict", sealed.publish(changed))
        branch = await branch.publish(changed)
        extra = size % (128 << 10)
        assert (await red.stats())["volumes"]["stored_bytes"] == size + extra
        assert await sealed.download() == await root.download() == await other.download() == tree
        assert await branch.download() == changed
        history = host.verify_history(host.inspect(), empty=True)
        assert (
            history["volume_bytes"] == 2 * size + extra
            and history["volume_logical_bytes"] == 4 * size
        )
        print("PASS  sealed fork, one changed block, independent Group accounting and replay")

        path.write_bytes(rng.randbytes(500 << 10))
        await expect("StorageCapacityExceeded", root.publish(WorkspaceArchive.pack(directory)))
        assert await root.refresh() == root and await root.download() == tree
        assert host.inspect()["volumes"]["stored_bytes"] == 2 * size + extra
        key = host.provision("limited", principal="developer")
        pair = await begin(root, changed, client=key)
        operator(host, "revoke", "--token-file", host.root / "limited")
        await expect("PermissionDenied", finish(pair, changed.data))
        _, writer = await begin(root, changed)
        writer.write(changed.data[:100])
        await writer.drain()
        host.crash()
        await close(writer)
        host.start()
        assert await root.refresh() == root and await sealed.download() == tree
        results = await asyncio.gather(
            root.publish(tree), root.publish(changed), return_exceptions=True
        )
        assert sum(isinstance(r, AgentBoxError) and r.code == "Conflict" for r in results) == 1
        new = next(r for r in results if isinstance(r, Volume))
        assert await root.refresh() == new and new.version == 2
        await expect("Conflict", root.download())
        await expect("Conflict", root.fork("stale"))
        assert not rows(host, "reserve")
        print("PASS  failed publish rollback, mid-upload revocation, crash and competing writers")

        archive = host.root / "snapshot.abxt"

        async def invoke(op, *values):
            return json.loads(await cli(host, "volume-" + op, red.id, *values))

        receipt = await invoke("backup", sealed.id, archive, "--version", "1")
        assert receipt["sha256"] == tree.sha256
        item = await invoke("create", "imported")
        values = (
            item["id"],
            archive,
            "--version",
            "0",
            "--sha256",
            tree.sha256,
            "--request-id",
            "cli",
        )
        upload = await invoke("import", *values)
        assert upload == await invoke("import", *values)
        fork = await invoke("fork", item["id"], "cli-snapshot", "--version", "1", "--sealed")
        assert fork["sealed"] and len(await invoke("list")) == 5
        for head in (fork, upload):
            deleted = await invoke(
                "delete", head["id"], "--version", "1", "--request-id", head["id"]
            )
            assert deleted == head
            assert deleted == await invoke(
                "delete", head["id"], "--version", "1", "--request-id", head["id"]
            )
        replacement = await red.create_volume("imported")
        assert replacement.id != item["id"]
        await expect("NotFound", red.open_volume(item["id"]))
        await blue.delete()
        assert host.inspect()["volumes"]["stored_bytes"] == size + extra
        print("PASS  CLI backup, import, replay, name reuse and independent deletion")

        async with red.lease("producer", image=host.digest) as agent:
            checkout = await replacement.checkout(agent, "/workspace/working")
            await expect("Conflict", sealed.checkout(agent, "/workspace/working"))
            assert (await checkout.run(["sh", "-c", "echo result > output"])).code == 0
            committed = await checkout.save(request_id="checkin")
            assert committed.version == 1
            readonly = await sealed.checkout(agent, "/workspace/frozen")
            assert (await readonly.run(["stat", "-c", "%s", "cache"])).stdout.strip() == str(
                len(data)
            ).encode()
            await expect("Conflict", readonly.save())
            held = await begin(committed, tree, agent=agent.id)
        await expect("StaleLease", finish(held, tree.data))
        assert await committed.refresh() == committed
        async with red.lease("consumer", image=host.digest) as next_agent:
            copy = await committed.checkout(next_agent, "/workspace/other")
            assert (await copy.run(["cat", "output"])).stdout == b"result\n"
            await committed.delete()
            await expect("NotFound", copy.save())
        await branch.delete()
        await new.delete()
        assert await sealed.download() == tree
        assert (await red.stats())["volumes"] == dict(
            count=1, stored_bytes=size, logical_bytes=size
        )
        for i in range(15):
            await sealed.fork("v" + str(i))
        await expect("CapacityExceeded", sealed.fork("overflow"))
        await red.delete()
        report = host.verify_history(host.inspect(), empty=True)
        assert report["volume_bytes"] == report["volume_logical_bytes"] == 0
        assert host.inspect()["volumes"] == dict(count=0, stored_bytes=0, logical_bytes=0)
        assert metrics(host)["agentbox_host_volume_stored_bytes"] == 0
        print("PASS  private copy, lease fence during save, bounded volume count and final refund")


if __name__ == "__main__":
    asyncio.run(exercise(options()))
