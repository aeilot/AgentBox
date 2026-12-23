"""W3. Versioned Group projects, writer fences, interrupted publication and restore."""

import asyncio
import base64
import hashlib
import json
import sqlite3
import subprocess
import sys
from contextlib import closing

from harness import Group, Host, options
from lifecycle import expect, project, rows
from policies import metrics
from recovery import backup


async def cli(host, *args, status=0):
    result = await asyncio.to_thread(
        subprocess.run,
        [sys.executable, "-m", "agentbox", *args],
        env=host.env("developer"),
        capture_output=True,
        timeout=100,
    )
    assert result.returncode == status, (result.returncode, result.stderr[:400])
    return result.stdout


async def partial(host, group, agent):
    first = await group._workspace("acquire", agent=agent.id)
    writer = first["writer"]
    info = first["workspace"]
    version = info["version"]
    payload = bytes(128 << 10)
    spec = dict(
        writer=writer,
        version=version,
        bytes=2 * len(payload),
        sha256=hashlib.sha256(payload * 2).hexdigest(),
    )
    await expect("Conflict", group._workspace("begin", **(spec | {"version": version - 1})))
    upload = (await group._workspace("begin", **spec))["upload"]
    append = dict(writer=writer, upload=upload, data=base64.b64encode(payload).decode(), offset=0)
    assert (await group._workspace("append", **append, request_id="part"))["received"] == len(
        payload
    )
    await expect("Conflict", group._workspace("append", **append))
    await expect("Conflict", group._workspace("commit", writer=writer, upload=upload))
    host.crash()
    await asyncio.to_thread(host.start)
    status = await group.workspace_info()
    assert status["version"] == version and status["sha256"] == info["sha256"]
    assert status["staged_bytes"] == 2 * len(payload) and status["uploaded_bytes"] == len(payload)
    sample = metrics(host)
    assert sample["agentbox_host_workspace_staged_bytes"] == 2 * len(payload)
    assert sample["agentbox_host_workspace_uploaded_bytes"] == len(payload)
    assert (await group._workspace("append", **append, request_id="part"))["received"] == len(
        payload
    )
    await group._workspace("append", **(append | {"offset": len(payload)}))
    await expect("InvalidInput", group._workspace("commit", writer=writer, upload=upload))
    assert (await group.workspace_info())["version"] == version
    await agent.stop()
    await group.wait_reclaimed(agent.batch_id)
    await expect("StaleLease", group._workspace("commit", writer=writer, upload=upload))
    assert host.inspect()["workspace"]["staged_bytes"] == 0
    assert await group.workspace_info() == (info | {"busy": False})


async def cross_group(args):
    with Host(args, slots=1) as host:
        a, b = await project(host, "a"), await project(host, "b")
        await a.prewarm(count=1, **host.profile)
        spec = dict(host.profile, warm="required", auto_save=True)
        async with a.workspace("one", **spec) as first:
            assert (await first.run(["sh", "-c", "echo alpha > saved"])).code == 0
        async with b.workspace("two", **spec) as second:
            assert second.version == 0
            assert (
                await second.run(["sh", "-c", "test ! -e saved && echo beta > saved"])
            ).code == 0
        async with a.workspace("three", **spec) as last:
            assert (await last.run(["cat", "saved"])).stdout == b"alpha\n"
            assert last.version == 1
        assert len(rows(host, "reserve")) == 1 and len(rows(host, "reset_ok")) == 3
        await a.delete()
        await b.delete()
        assert host.inspect()["workspace"]["bytes"] == 0
        host.verify_history(host.inspect())
        print("PASS  one clean snapshot VM, two Group projects, three resets, no file sharing")


async def exercise(args):
    await cross_group(args)
    host = Host(args, slots=2, pool=False)
    host.args += ["--workspace-budget-mib", "3"]
    with host:
        group = await project(host, "developer", allow=False)
        other = await project(host, "second", allow=False)
        spec = dict(image=host.digest)
        async with group.lease("ephemeral", **spec) as one:
            assert (await one.run(["touch", "temporary"])).code == 0
            await group.put("control", b"kept")
        async with group.lease("blank", **spec) as two:
            assert (await two.run(["sh", "-c", "test ! -e temporary"])).code == 0
        assert await group.get("control") == b"kept"
        assert (await group.workspace_info())["version"] == 0
        source = host.root / "sample"
        source.mkdir()
        fixture = bytes(range(256)) * 4096
        (source / "library.py").write_text("def add(a, b): return a - b\n")
        (source / "check.py").write_text("from library import add\nassert add(3, 4) == 7\n")
        (source / "data.bin").write_bytes(fixture)
        flags = ["--allow-dev"] if args.dev else []
        run = ["run", *flags, "--workspace", "--group", group.id]
        await cli(
            host,
            *run,
            "--project-from",
            source,
            "--project-version",
            "0",
            "--",
            "python3",
            "check.py",
            status=1,
        )
        current = await group.workspace_info()
        assert current["version"] == 1 and current["bytes"] > len(fixture)
        assert await group.artifacts() and (await group.stats())["usage"]["storage_bytes"] == 4
        await expect(
            "NotFound",
            host.client("second").request(
                "workspace", group=group.id, action={"kind": "read", "version": 1, "offset": 0}
            ),
        )
        async with group.workspace("editor", expected_version=1, **spec) as editor:
            assert editor.version == 1
            async with group.lease("contender", **spec) as competing:
                await expect("Busy", group._workspace("acquire", agent=competing.id))
                await expect("Conflict", group.clear_workspace(1))
                assert (await competing.run(["sh", "-c", "test ! -e project"])).code == 0
            fixed = await editor.run(
                [
                    "sh",
                    "-c",
                    "echo 'def add(a, b): return a + b' > library.py; printf kept > kept.txt; exit 19",
                ]
            )
            assert fixed.code == 19
            assert (await editor.save(request_id="publish"))["version"] == 2
            assert (await editor.save())["version"] == 2
            await expect("Conflict", group._workspace("read", version=1, offset=0))
            assert (await editor.run(["cp", "data.bin", "too-big"])).code == 0
            await expect("StorageCapacityExceeded", editor.save())
            assert host.inspect()["workspace"]["staged_bytes"] == 0
        await expect("StaleLease", editor.save())
        await partial(host, group, await group.spawn("interrupted", **spec))
        await cli(host, *run, "--project-version", "2", "--", "python3", "check.py")
        assert await cli(host, *run, "--", "cat", "kept.txt") == b"kept"
        assert json.loads(await cli(host, "workspace-info", group.id))["version"] == 2
        destination = host.root / "export"
        saved = json.loads(await cli(host, "workspace-export", group.id, destination))
        assert (destination / "data.bin").read_bytes() == fixture
        assert not (destination / "too-big").exists()
        assert (source / "library.py").read_text().strip().endswith("a - b")
        assert sorted(p.name for p in destination.iterdir()) == [
            "check.py",
            "data.bin",
            "kept.txt",
            "library.py",
        ]
        async with other.workspace("unrelated", **spec) as empty:
            assert empty.version == 0
            assert (await empty.run(["sh", "-c", "test ! -e kept.txt"])).code == 0
        await other.delete()
        before = host.inspect()
        assert host.verify_history(before, empty=True)["workspace_bytes"] == saved["bytes"]
        assert before["workspace"]["bytes"] == saved["bytes"]
        assert "kept.txt" not in json.dumps(host.audit())
        host.proc.terminate()
        assert await asyncio.to_thread(host.proc.wait, 30) == 0
        archive = host.root / "save.sqlite"
        saved_ledger = backup("save", "--state-dir", host.db, "--out", archive)
        target = Host(args, slots=1, pool=False)
        backup(
            "restore",
            "--backup",
            archive,
            "--state-dir",
            target.db,
            "--sha256",
            saved_ledger["sha256"],
        )
        client = target.provision("replacement", allow=False, principal="developer")
        with target:
            again = await Group.open(group.id, client=client)
            assert await again.workspace_info() == saved
            async with again.workspace("restored", **spec) as restored:
                assert (await restored.run(["cat", "kept.txt"])).stdout == b"kept"
            await expect("Conflict", again.clear_workspace(1))
            erased = await again.clear_workspace(2, request_id="erase")
            assert erased["bytes"] == 0 and erased["version"] == 3
            assert erased == await again.clear_workspace(2, request_id="erase")
            assert (await again.stats())["workspace"] == erased
            await again.delete()
            target.verify_history(target.inspect(), empty=True)

        host.start()
        unclosed = await group.spawn("forced", **spec)
        await group._workspace("acquire", agent=unclosed.id)
        await group.delete(force=True)
        assert host.inspect()["workspace"]["bytes"] == 0
        host.verify_history(host.inspect(), empty=True)
        # A consistent SQLite file with incorrect workspace bytes must be rejected.
        with closing(sqlite3.connect(archive)) as db:
            db.execute("UPDATE workspace_chunks SET body=zeroblob(length(body)) WHERE offset=0")
            db.commit()
        corrupt = hashlib.sha256(archive.read_bytes()).hexdigest()
        error = backup(
            "restore",
            "--backup",
            archive,
            "--state-dir",
            host.root / "broken",
            "--sha256",
            corrupt,
            success=False,
        )
        assert b"workspace digest" in error
        print(
            "PASS  W3 1 -> 0 tests, separate clients, independent quotas, writer fencing, interruption, backup and delete"
        )


if __name__ == "__main__":
    asyncio.run(exercise(options()))
