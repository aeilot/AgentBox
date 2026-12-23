"""W8. Portable Group files, independent clones, interrupted import and rollback."""

import asyncio
import hashlib
import json

from harness import Group, Host, options
from lifecycle import expect, project, rows
from policies import operator
from workspaces import cli

# isort: split
from agentbox import WorkspaceArchive
from agentbox.transport import close, response


def files(path):
    path.mkdir()
    (path / "run").write_bytes(b"#!/bin/sh\nprintf portable")
    (path / "run").chmod(0o700)
    (path / "binary").write_bytes(bytes(range(256)) * 1024)
    return WorkspaceArchive.pack(path)


async def start(group, archive, version, key, *, client=None, digest=None):
    request = dict(
        op="import_workspace",
        group=group.id,
        version=version,
        bytes=len(archive.data),
        sha256=digest or archive.sha256,
    )
    ready, reader, writer = await (client or group._client)._begin(request, key)
    assert ready == {"ready": len(archive.data)}
    return reader, writer


async def finish(pair, data):
    reader, writer = pair
    try:
        writer.write(data)
        await writer.drain()
        writer.write_eof()
        return await response(reader)
    finally:
        await close(writer)


async def exercise(args):
    host = Host(args, slots=1, pool=False)
    host.args += ["--workspace-budget-mib", "2"]
    with host:
        source = await project(host, "developer", allow=False)
        remote = await project(host, "remote", allow=False)
        client = host.client("developer")
        clone = await Group.create(client=client, name="clone", cpu=1, memory=768)
        archive = files(host.root / "from-boxlite")
        pin = archive.sha256
        now = await source.import_workspace(archive, expected_version=0, request_id="first")
        assert now["version"] == 1 and now["sha256"] == pin
        assert await source.import_workspace(archive, expected_version=0, request_id="first") == now
        await expect("Conflict", source.import_workspace(archive, expected_version=0))
        await expect("Conflict", source.clone_workspace(clone.id, version=2, sha256=pin))
        await expect("NotFound", source.clone_workspace(remote.id, version=1, sha256=pin))
        saved = host.root / "project.abxt"
        backup = json.loads(await cli(host, "workspace-backup", source.id, saved))
        assert backup["sha256"] == pin
        assert WorkspaceArchive.read(saved, sha256=pin) == archive
        cloned = json.loads(
            await cli(
                host, "workspace-clone", source.id, clone.id, "--version", "1", "--sha256", pin
            )
        )
        assert cloned == now
        await expect("Conflict", source.clone_workspace(clone.id, version=1, sha256=pin))
        assert not rows(host, "reserve")
        print("PASS  offline backup and clone, version fences, receipts and principal isolation")

        broken = archive.data[:-8] + b"mismatch"
        await expect("InvalidInput", finish(await start(source, archive, 1, "bad"), broken))
        await expect(
            "InvalidInput",
            finish(
                await start(
                    source, archive, 1, "untrusted", digest=hashlib.sha256(broken).hexdigest()
                ),
                broken,
            ),
        )
        await expect(
            "InvalidInput", finish(await start(source, archive, 1, "short"), archive.data[:8])
        )
        await expect(
            "InvalidInput", finish(await start(source, archive, 1, "extra"), archive.data + b"!")
        )
        key = host.provision("short", principal="developer")
        pair = await start(source, archive, 1, "revoke", client=key)
        operator(host, "revoke", "--token-file", host.root / "short")
        await expect("PermissionDenied", finish(pair, archive.data))
        _, writer = await start(source, archive, 1, "partial")
        writer.write(archive.data[:4096])
        await writer.drain()
        host.crash()
        await close(writer)
        host.start()
        assert await source.workspace_info() == now
        assert await source.import_workspace(archive, expected_version=0, request_id="first") == now
        assert host.inspect()["workspace"]["staged_bytes"] == 0
        assert not rows(host, "reserve")
        print("PASS  bad digest, corrupt tree, partial upload, late revocation and daemon recovery")

        async with clone.workspace("update", image=host.digest) as checkout:
            assert (await checkout.run(["./run"])).stdout == b"portable"
            await expect("Busy", clone.import_workspace(archive, expected_version=1))
            assert (await checkout.run(["sh", "-c", "echo changed > binary"])).code == 0
            modified = await checkout.save()
        assert modified["version"] == 2 and modified["sha256"] != pin
        assert await source.workspace_info() == now
        assert (await clone.workspace_info())["sha256"] != pin
        held = await start(clone, archive, 2, "inflight")
        other = await start(source, archive, 1, "second")
        await expect("CapacityExceeded", start(clone, archive, 2, "third"))
        await close(other[1])
        restored = json.loads(
            await cli(host, "workspace-import", clone.id, saved, "--sha256", pin, "--version", "2")
        )
        assert restored["version"] == 3 and restored["sha256"] == pin
        await expect("Conflict", finish(held, archive.data))
        assert await clone.workspace_info() == restored
        assert await source.workspace_info() == now
        assert await remote.import_workspace(archive, expected_version=0) == now
        (host.root / "from-boxlite" / "binary").write_bytes(bytes(1500 << 10))
        large = WorkspaceArchive.pack(host.root / "from-boxlite")
        await expect("StorageCapacityExceeded", source.import_workspace(large, expected_version=1))
        assert await source.workspace_info() == now
        await clone.export_workspace(host.root / "rehearsal")
        assert WorkspaceArchive.pack(host.root / "rehearsal") == archive
        host.verify_history(host.inspect(), empty=True)
        for group in (source, clone, remote):
            await group.delete()
        assert host.inspect()["workspace"]["bytes"] == 0
        host.verify_history(host.inspect(), empty=True)
        print(
            "PASS  independent writes, rollback, concurrent import, storage budget and ledger replay"
        )


if __name__ == "__main__":
    asyncio.run(exercise(options()))
