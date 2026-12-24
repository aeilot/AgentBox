"""Destructive failure injection confined to a disposable, dedicated test service."""

import asyncio
import json
import os
import signal
import sqlite3
import subprocess
import time
from contextlib import closing
from pathlib import Path

from harness import AgentBoxError, Group, Host, options
from lifecycle import expect, project, rows


async def eventually(predicate, limit=60):
    async with asyncio.timeout(limit):
        while not predicate():  # noqa: ASYNC110 - observed through a separate daemon process
            await asyncio.sleep(0.06)


def maintenance_cycle(host):
    # Hold the writer until the temporary daemon has stopped. It must
    # never freeze while holding the transaction that resume needs.
    with closing(sqlite3.connect(host.db / "ledger.sqlite", isolation_level=None)) as db:
        db.execute("BEGIN IMMEDIATE")
        host.proc.send_signal(signal.SIGSTOP)
        try:
            _, status = os.waitpid(host.proc.pid, os.WUNTRACED)
            assert os.WIFSTOPPED(status)
            db.execute("ROLLBACK")
            for action in ("pool-drain", "pool-resume"):
                subprocess.run([host.daemon, action, "--state-dir", host.db], check=True, timeout=8)
        finally:
            host.proc.send_signal(signal.SIGCONT)


async def pending_admissions(host):
    def pending():
        uri = (host.db / "ledger.sqlite").as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as db:
            return (
                db.execute(
                    "SELECT count(*) FROM requests WHERE admitting AND reply IS NULL"
                ).fetchone()[0]
                == 1
            )

    opts = dict(warm="required", timeout_s=25, request_id="waiting", **host.profile)
    revoked = await project(host, "revoked")
    request = asyncio.create_task(revoked.spawn("r", **opts))
    await eventually(pending)
    await asyncio.to_thread(
        subprocess.run,
        [host.daemon, "revoke", "--state-dir", host.db, "--token-file", host.root / "revoked"],
        check=True,
    )
    await expect("PermissionDenied", request)

    # A sleeping admission can miss a fast close/open cycle. Freeze just
    # our disposable control process so it only observes the resumed state.
    queued = await project(host, "queued")
    request = asyncio.create_task(queued.spawn("r", **opts))
    await eventually(pending)
    await asyncio.to_thread(maintenance_cycle, host)
    await expect("PermissionDenied", request)
    await expect("PermissionDenied", queued.spawn("r", **opts))
    await queued.delete()
    print("PASS  request missing an entire maintenance window cannot bind on resume")

    waiting = await project(host, "waiting")
    request = asyncio.create_task(waiting.spawn("r", **opts))
    await eventually(pending)
    host.crash()
    await expect("OutcomeUnknown", request)
    await asyncio.to_thread(host.start)
    await expect("IsolationUnavailable", waiting.spawn("r", **opts))
    assert not rows(host, "reserve")
    await waiting.delete()
    print("PASS  revoked credentials and interrupted batch cannot commit later")


def damage_test_baseline(host, slot):
    # A storage fault in the disposable test directory, outside the active VMM.
    path = host.db / "slots" / slot / "baseline.qcow2"
    assert path.stat().st_mode & 0o777 == 0o400
    assert not (path.parent / "vmm/state.qcow2").exists()
    path.chmod(0o600)
    with path.open("ab") as f:
        f.write(b"corrupt-test-baseline")
    return path


async def race_and_corrupt(host):
    groups = [await project(host, name) for name in ("red", "blue")]
    await groups[0].prewarm(count=3, **host.profile)
    await eventually(lambda: len(rows(host, "prepared")) == 3)
    opts = dict(warm="required", request_id="race", timeout_s=2, **host.profile)
    results = await asyncio.gather(
        *(g.spawn_many(("c", "r", "t"), **opts) for g in groups), return_exceptions=True
    )
    errors = [r for r in results if isinstance(r, AgentBoxError)]
    assert len(errors) == 1 and errors[0].code == "PoolTimeout", results
    (agents,) = [r for r in results if isinstance(r, list)]
    loser = next(g for g in groups if g is not agents[0].group)
    assert not await loser.agents()
    assert len(rows(host, "bind")) == 3
    assert len(await agents[0].group.agents()) == 3
    binding = rows(host, "bind")[-1]
    path = damage_test_baseline(host, binding["slot"])
    # Two verified slots must leave inventory when the third reset fails.
    failed = next(a for a in agents if a.id == binding["agent"])
    await asyncio.gather(*(a.stop() for a in agents if a != failed))
    await eventually(lambda: len(rows(host, "reset_ok")) == 2)
    await failed.stop()
    report = await agents[0].group.wait_reclaimed("race", timeout_s=30)
    assert (report.reset_verified, report.destroyed) == (2, 1), report
    assert not path.exists()
    (failure,) = [q for q in rows(host, "quarantine") if q["reason"] == "reset_failed"]
    assert failure["slot"] == binding["slot"] and failure["generation"] == 0
    assert failure["shim"] == {"failed": "digest", "errno": None}, failure
    assert failure["oom_kills"] == (0 if "--cgroup-root" in host.args else None)
    await expect(
        "PermissionDenied",
        loser.spawn_many(("c", "r", "t"), timeout_s=1, warm="required", **host.profile),
    )
    assert len(rows(host, "reserve")) == 3 and not await loser.agents()
    assert all(r["slot"] != binding["slot"] for r in rows(host, "reset_ok"))
    await eventually(lambda: host.inspect()["slots"] == 0)
    assert host.pool_status()["reset_blocked"]
    await asyncio.to_thread(
        subprocess.run, [host.daemon, "pool-resume", "--state-dir", host.db], check=True, timeout=8
    )
    assert not host.pool_status()["draining"]
    # The consumed error key remains terminal after capacity changes.
    await expect("PoolTimeout", loser.spawn_many(("c", "r", "t"), **opts))
    await asyncio.gather(*(g.delete() for g in groups))
    print("PASS  contested batch, failed reset quarantined and destroyed, no cold replacement")


async def shim_status(host, slot):
    reader, writer = await asyncio.open_unix_connection(str(host.db / "slots" / slot / "shim.sock"))
    writer.write(b'\x00{"action":"status"}\n')
    await writer.drain()
    status = json.loads(await reader.readline())
    writer.close()
    await writer.wait_closed()
    if status["slot"] != slot or status["shim_pid"] <= 1:
        raise RuntimeError("not the test shim")
    return status


async def fail_third_binding(host):
    group = await project(host, "partial")
    await group.prewarm(count=3, **host.profile)
    await eventually(lambda: host.inspect()["states"].get("ready", {}).get("count") == 3)
    uri = (host.db / "ledger.sqlite").as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        slots = [
            s
            for (s,) in db.execute(
                "SELECT id FROM slots WHERE state='ready' ORDER BY changed_ms,id"
            )
        ]
    assert len(slots) == 3
    status = await shim_status(host, slots[2])
    if status["phase"] != "ready":
        raise RuntimeError("last test VM is not ready")
    pid = status["shim_pid"]
    count = len(rows(host, "exec"))
    os.kill(pid, signal.SIGSTOP)
    try:
        request = asyncio.create_task(
            group.spawn_many(
                ["c", "r", "t"],
                warm="required",
                request_id="incomplete",
                timeout_s=2,
                **host.profile,
            )
        )
        await eventually(
            lambda: host.inspect()["states"].get("binding", {}).get("count") == 3, limit=3
        )
        async with asyncio.timeout(1):
            while (await shim_status(host, slots[1]))["phase"] != "bound":  # noqa: ASYNC110 - external shim
                await asyncio.sleep(0.01)
        assert (await shim_status(host, slots[0]))["phase"] == "bound"
        assert not await group.agents()
        await expect("IsolationUnavailable", request)
    finally:
        os.kill(pid, signal.SIGCONT)
    assert not await group.agents() and len(rows(host, "exec")) == count
    assert any(r["group"] == group.id for r in rows(host, "batch_aborted"))
    await eventually(lambda: host.inspect()["slots"] == 0, limit=30)
    assert (await group.stats())["usage"]["reserved_bytes"] == 0
    await group.delete()
    print("PASS  two shims bound, third unresponsive, zero partial execution, full rollback")


async def shim_death(host):
    group = await project(host, "shim-loss")
    # On Apple Silicon test loss of the private control channel (VZ) or
    # retirement over the slot-specific QMP socket (guarded HVF).
    if host.accel in ("apple", "hvf-guarded") or not (await host.client("shim-loss").info())["dev"]:
        agent = await group.spawn("vm", **host.profile)
        slot = rows(host, "bind")[-1]["slot"]
        status = await shim_status(host, slot)
        if status["lease"] != agent.id:
            raise RuntimeError("unrelated test lease")
        os.kill(status["shim_pid"], signal.SIGKILL)
        report = await group.wait_reclaimed(agent.batch_id, timeout_s=20)
        assert report.destroyed == 1 and report.reset_verified == 0
        state = host.inspect()
        assert state["slots"] == state["reserved_mib"] == 0
        print("PASS  shim SIGKILL retires the VM and settles capacity")
    await group.delete()


async def expires_without_daemon(host):
    group = await project(host, "expiration")
    await group.prewarm(count=1, **host.profile)
    agent = await group.spawn("lease", warm="required", lease_s=2, **host.profile)
    stream = await agent.exec(["sleep", "60"], timeout_s=60)
    frozen = None
    if not (await host.client("expiration").info())["dev"]:
        slot = rows(host, "bind")[-1]["slot"]
        status = await shim_status(host, slot)
        if status["lease"] != agent.id:
            raise RuntimeError("unrelated test lease")
        frozen = status["shim_pid"]
    # Orphaning an already stopped process group can itself send SIGHUP.
    # Kill the daemon FIRST, then confirm a genuine live, stopped shim.
    host.crash()
    if frozen:
        os.kill(frozen, signal.SIGSTOP)
        await asyncio.sleep(0.25)
        stat = await asyncio.to_thread(Path(f"/proc/{frozen}/stat").read_text)
        assert stat.rsplit(") ", 1)[1].startswith("T "), stat
        assert not stream._task.done()
        assert agent.expires_ms - time.time() * 1000 > 500
    async with asyncio.timeout(10):
        await expect("OutcomeUnknown", stream.wait())
    if frozen:
        delay = time.time() * 1000 - agent.expires_ms
        assert -75 <= delay < 1500, delay
        print(f"watchdog closed the frozen stream at deadline + {delay:.1f} ms")
    await asyncio.to_thread(host.start)
    report = await group.wait_reclaimed(agent.batch_id, timeout_s=20)
    assert (report.reset_verified, report.destroyed) == (0, 1)
    assert (await group.stats())["usage"]["reserved_bytes"] == 0
    await expect("StaleLease", agent.exec(["id"]))
    await group.delete()
    print("PASS  independent expiry and crash reconciliation", "with frozen shim" if frozen else "")


async def vmm_exit(host):
    group = await project(host, "vmm")
    await group.prewarm(count=1, **host.profile)
    agent = await group.spawn("agent", warm="required", **host.profile)
    binding = rows(host, "bind")[-1]
    assert binding["agent"] == agent.id
    prepared = next(s for s in rows(host, "prepared") if s["slot"] == binding["slot"])
    pid_file = host.db / "slots" / binding["slot"] / "vmm/vmm.pid"
    pid = int(pid_file.read_text())
    if pid <= 1 or pid != prepared["proof"]["vm_pid"]:
        raise RuntimeError("not the test VM")
    os.kill(pid, signal.SIGKILL)
    report = await group.wait_reclaimed(agent.batch_id, timeout_s=20)
    assert report.destroyed == 1 and report.reset_verified == 0
    await expect("StaleLease", agent.exec(["id"]))
    assert (await group.stats())["usage"]["reserved_bytes"] == 0
    await group.delete()
    print("PASS  VMM death, no lease resurrection")


async def single_use(host):
    group = await project(host, "cold", allow=False)
    agent = await group.spawn("single", image=host.digest)
    binding = rows(host, "bind")[-1]
    assert not (host.db / "slots" / binding["slot"] / "baseline.qcow2").exists()
    assert (await agent.run(["id"])).code == 0
    await agent.stop()
    report = await group.wait_reclaimed(agent.batch_id, timeout_s=20)
    assert report.destroyed == 1 and report.reset_verified == 0
    await group.delete()
    assert not list((host.db / "slots").iterdir())
    print("PASS  default one-shot isolation with no snapshot")


async def forced_delete(host):
    group = await project(host, "cancel")
    agent = await group.spawn("busy", **host.profile)
    task = await agent.exec(["sleep", "60"])
    await group.delete(force=True)
    await expect("StaleLease", task.wait())
    await expect("NotFound", Group.open(group.id, client=host.client("cancel")))
    assert any(item.get("agent") == agent.id for item in rows(host, "destroyed"))
    assert not any(item.get("agent") == agent.id for item in rows(host, "reset_ok"))
    print("PASS  forced deletion of a busy lease cannot publish a dirty VM")


async def suite(host):
    await pending_admissions(host)
    await race_and_corrupt(host)
    await expires_without_daemon(host)
    await vmm_exit(host)
    await single_use(host)
    await forced_delete(host)
    await fail_third_binding(host)
    await shim_death(host)
    assert not host.verify_history(host.inspect(), empty=True)["reset_blocked"]


if __name__ == "__main__":
    with Host(options()) as host:
        asyncio.run(suite(host))
