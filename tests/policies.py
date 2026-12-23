"""Live policy boundaries. These commands target only a temporary test service."""

import asyncio
import subprocess
import time

from faults import damage_test_baseline, eventually
from harness import AgentBoxError, Group, Host, options
from lifecycle import expect, isolation, project, read_exact, rows


def operator(host, action, *args, success=True):
    proc = subprocess.run(
        [host.daemon, action, "--state-dir", host.db, *args],
        capture_output=True,
        timeout=10,
    )
    assert (proc.returncode == 0) == success, proc.stderr
    return proc.stderr


def metrics(host):
    text = subprocess.check_output(
        [host.daemon, "pool-status", "--state-dir", host.db, "--prometheus"], text=True
    )
    assert text.endswith("\n")
    samples = [row.split() for row in text.splitlines() if not row.startswith("#")]
    result = {name: float(value) for name, value in samples}
    assert len(result) == len(samples)
    return result


async def replacement(host):
    profile = dict(host.profile, reuse="fresh", warm="required")
    first, second = [await project(host, name) for name in ("first", "second")]
    assert (await host.client("first").info())["pool_strategy"] == "replace"
    seen = set()
    for turn, group in enumerate([first, second]):
        await eventually(lambda: host.inspect()["states"].get("ready", {}).get("count") == 2)
        inventory = host.inspect()
        assert inventory["snapshot_slots"] == 0 and inventory["pooled_slots"] == 2
        assert inventory["created"] == 2 * (turn + 1)
        agents = await group.spawn_many(["one", "two"], **profile)
        status = host.pool_status()
        assert status["writer_locked"] and status["strategy"] == "replace"
        assert status["target"] == status["states"]["leased"] == 2
        assert status["groups_mib"] == status["reserved_mib"] == 1536 and not status["pool_mib"]
        assert status["quarantines_last_1000_events"] == 0
        await isolation(agents, turn == 0)
        for item in rows(host, "bind")[-2:]:
            assert item["slot"] not in seen and item["generation"] == 0
            seen.add(item["slot"])
            root = host.db / "slots" / item["slot"]
            assert not list(root.rglob("*.qcow2"))
        await asyncio.gather(*(a.stop() for a in agents))
        receipt = await group.wait_reclaimed(agents[0].batch_id)
        assert receipt.destroyed == 2 and receipt.reset_verified == 0
        await group.delete()
    assert not rows(host, "reset_ok") and len(rows(host, "destroyed")) == 4
    assert len(seen) == 4
    print("PASS  prebooted single-use inventory, no snapshot, four distinct reservations")


async def stop_refill(host):
    # The lifetime lock exists before the control socket. Terminate the service
    # as soon as it has launched either VMM, without waiting for the first lease.
    await eventually(lambda: any((host.db / "slots").glob("*/vmm/vmm.pid")))
    host.proc.terminate()
    assert await asyncio.to_thread(host.proc.wait, 30) == 0
    inventory = host.inspect()
    assert inventory["created"] == inventory["destroyed"] == 2
    assert inventory["slots"] == 0 and inventory["reserved_mib"] == 0
    assert not host.pool_status()["writer_locked"]
    print("PASS  shutdown during background refill reclaims all reservations")


async def rotation(host):
    group = await project(host, "rotate")
    single_use = host.provision("fresh", principal="rotate", snapshot=False)
    assert not (await single_use.info())["global"]
    restricted = await Group.open(group.id, client=single_use)
    await expect("PermissionDenied", restricted.prewarm(count=1, **host.profile))
    await expect("PermissionDenied", restricted.spawn("denied", **host.profile))
    await expect("IsolationUnavailable", group.spawn("s", image=host.digest, reuse="fresh"))
    await group.prewarm(count=1, **host.profile)
    for i in range(2):
        agent = await group.spawn("s", warm="required", **host.profile)
        await expect("PermissionDenied", (await restricted.agent(agent.id)).exec(["id"]))
        await isolation([agent], i == 0)
        await agent.stop()
        report = await group.wait_reclaimed(agent.batch_id)
        assert (report.reset_verified, report.destroyed) == (1 - i, i)
    assert len(rows(host, "prepared")) == 1 and host.inspect()["slots"] == 0
    await group.delete()
    print("PASS  fresh-only credentials and profiles reject snapshots, generation limit retires VM")


async def reset_fault(host):
    """An unverified reset must block every new global admission, even after a restart."""
    first, second, third = [await project(host, name) for name in ("peer", "returning", "waiting")]
    await eventually(lambda: host.pool_status()["states"] == {"ready": 2})
    spec = dict(host.profile, warm="required", lease_s=180)
    active = await first.spawn("existing", **spec)
    stream = await active.exec(["cat"])
    bad = await second.spawn("returning", **spec)
    initial = {r["slot"] for r in rows(host, "bind")}
    assert len(initial) == 2
    damage_test_baseline(host, rows(host, "bind")[-1]["slot"])
    request = dict(spec, timeout_s=25, request_id="already-waiting")
    waiting = asyncio.create_task(third.spawn("third", **request))
    await eventually(lambda: host.pool_status()["pending_admissions"] == 1)
    await bad.stop()
    assert (await second.wait_reclaimed(bad.batch_id)).destroyed == 1
    await expect("PermissionDenied", waiting)
    host.crash()
    status = host.pool_status()
    assert status["reset_blocked"] and status["draining"] and not status["paused"]
    assert host.verify_history(host.inspect())["reset_blocked"]
    assert metrics(host)["agentbox_pool_reset_blocked"] == 1
    assert status["reset_fault_seq"] > status["last_quarantine_seq"]
    (fault,) = rows(host, "pool_reset_fault")
    assert fault["quarantine_seq"] == status["last_quarantine_seq"]
    assert b"reservations still present" in operator(host, "pool-resume", success=False)
    await asyncio.to_thread(host.start)
    assert host.inspect()["pool_draining"]
    assert not (await host.client("waiting").info())["global"]
    await expect("PermissionDenied", third.prewarm(count=1, **host.profile))
    await expect("PermissionDenied", third.spawn("other", **spec))
    private = await third.spawn("private", image=host.digest)
    assert (await private.run(["id"])).code == 0
    await private.stop()
    assert (await third.wait_reclaimed(private.batch_id)).destroyed == 1
    await stream.write(b"still live\n")
    await stream.close_stdin()
    assert (await stream.collect()).stdout == b"still live\n"
    await active.stop()
    assert (await first.wait_reclaimed(active.batch_id)).destroyed == 1
    assert host.inspect()["reserved_mib"] == 0
    assert {r["slot"] for r in rows(host, "reserve") if r["pooled"]} == initial
    operator(host, "pool-resume")
    assert metrics(host)["agentbox_pool_reset_blocked"] == 0
    assert rows(host, "pool_resume_fence")[-1]["reset_fault_seq"] == status["reset_fault_seq"]
    await eventually(lambda: host.pool_status()["states"] == {"ready": 2})
    await expect("PermissionDenied", third.spawn("third", **request))
    fresh = await third.spawn("new", **spec)
    assert rows(host, "bind")[-1]["slot"] not in initial
    await fresh.stop()
    assert (await third.wait_reclaimed(fresh.batch_id)).reset_verified == 1
    operator(host, "pool-drain")
    await eventually(lambda: host.inspect()["slots"] == 0)
    await asyncio.gather(*(g.delete() for g in (first, second, third)))
    assert not host.verify_history(host.inspect(), empty=True)["reset_blocked"]
    print("PASS  reset failure blocks refill and queued work across restart, live peer preserved")


async def maintenance(host):
    """A planned drain must not revoke an already committed lease."""
    first = await project(host, "active")
    second = await project(host, "queued")
    await eventually(lambda: host.pool_status()["states"] == {"ready": 2})
    spec = dict(host.profile, warm="required")
    active = await first.spawn("existing", **spec)
    stream = await active.exec(["cat"])
    await stream.write(b"before\n")
    assert await read_exact(stream.stdout, 7) == b"before\n"
    host.crash()
    try:
        operator(host, "pool-drain")
        status = host.pool_status()
        assert status["draining"] and not status["paused"] and not status["writer_locked"]
        exported = metrics(host)
        assert exported["agentbox_pool_draining"] == 1
        assert exported["agentbox_host_writer_locked"] == 0
        assert exported['agentbox_pool_slots{state="leased"}'] == 1
        assert exported['agentbox_pool_reserved_bytes{payer="groups"}'] == 768 * 1048576
        assert b"reservations still present" in operator(host, "pool-resume", success=False)
        await stream.write(b"during\n")
        assert await read_exact(stream.stdout, 7) == b"during\n"
    finally:
        await asyncio.to_thread(host.start)
    await eventually(lambda: host.pool_status()["states"] == {"leased": 1})
    assert not (await host.client("queued").info())["global"]
    await expect("PermissionDenied", second.prewarm(count=1, **host.profile))
    await expect("PermissionDenied", second.spawn("queued", **spec))
    await stream.close_stdin()
    assert (await stream.collect()).code == 0
    assert (await active.run(["id"])).code == 0
    private = await second.spawn("private", image=host.digest)
    await active.stop()
    assert (await first.wait_reclaimed(active.batch_id)).destroyed == 1
    assert not host.pool_status()["states"]
    assert host.inspect()["slots"] == 1 and not rows(host, "reset_ok")
    cleared = metrics(host)
    assert cleared.keys() == exported.keys()
    assert cleared['agentbox_pool_reserved_bytes{payer="groups"}'] == 0
    assert cleared["agentbox_host_writer_locked"] == 1
    operator(host, "pool-resume")
    assert not host.pool_status()["draining"]
    assert (await private.run(["id"])).code == 0
    pooled = await second.spawn("after", **spec)
    assert rows(host, "bind")[0]["slot"] != rows(host, "bind")[-1]["slot"]
    await asyncio.gather(private.stop(), pooled.stop())
    assert (await second.wait_reclaimed(pooled.batch_id)).reset_verified == 1
    await first.delete()
    await second.delete()
    assert len(rows(host, "pool_resume_fence")) == 1 and not rows(host, "quarantine")
    print("PASS  offline maintenance preserves active and private work, retires warm inventory")


async def low_space(host):
    group = await project(host, "watermark")
    agent = await group.spawn("worker", warm="required", **host.profile)
    await group.put("source", b"preserved", request_id="write")
    host.crash()
    # Raise the watermark without consuming real disk space.
    host.args.extend(["--min-free-mib", str(1 << 40)])
    await asyncio.to_thread(host.start)
    assert host.pool_status()["storage_pressure"]
    await group.put("source", b"preserved", request_id="write")
    await expect("StoragePressure", group.put("source", b"changed"))
    await expect("StoragePressure", group.prewarm(count=1, **host.profile))
    await expect("StoragePressure", agent.exec(["id"]))
    await expect("StoragePressure", group.spawn("new", **host.profile))
    assert await group.get("source") == b"preserved"
    await agent.stop()
    assert (await group.wait_reclaimed(agent.batch_id)).destroyed == 1
    await group.delete()
    inventory = host.inspect()
    assert inventory["slots"] == 0 and inventory["created"] == inventory["destroyed"] == 1
    print("PASS  low space denies new work and preserves reads, receipts and safe teardown")


async def interrupted(stream, start):
    async with asyncio.timeout(5):
        try:
            await stream.wait()
        except AgentBoxError as error:
            assert error.code in ("OutcomeUnknown", "StaleLease"), error
        else:
            raise AssertionError("stream outlived revocation")
    elapsed = time.monotonic() - start
    assert elapsed < 3, elapsed
    return round(elapsed * 1000)


async def emergency(host):
    public, private = [await project(host, name) for name in ("global", "private")]
    limited = host.provision("limited", allow=False, principal="global")
    steady = await private.spawn("steady", image=host.digest)
    live = await steady.exec(["cat"])
    await live.write(b"private\n")
    assert await read_exact(live.stdout, 8) == b"private\n"
    agent = await public.spawn("aborted", warm="required", **host.profile)
    other = await Group.open(public.id, client=limited)
    await expect("PermissionDenied", (await other.agent(agent.id)).exec(["id"]))
    doomed = await agent.exec(["cat"])
    host.crash()
    try:
        start = time.monotonic()
        operator(host, "pool-pause")
        elapsed = await interrupted(doomed, start)
        assert b"reservations still present" in operator(host, "pool-resume", success=False)
        assert host.inspect()["pool_paused"]
        status = host.pool_status()
        assert status["paused"] and not status["writer_locked"]
        await live.write(b"during pause\n")
        assert await read_exact(live.stdout, 13) == b"during pause\n"
    finally:
        await asyncio.to_thread(host.start)
    await eventually(lambda: host.inspect()["pooled_slots"] == 0)
    assert (await public.wait_reclaimed(agent.batch_id)).destroyed == 1
    assert not (await host.client("global").info())["global"]
    await expect("PermissionDenied", public.spawn("blocked", **host.profile))
    operator(host, "pool-resume")
    assert not host.inspect()["pool_paused"]
    next_agent = await public.spawn("after", warm="required", **host.profile)
    doomed = await next_agent.exec(["cat"])
    host.crash()
    try:
        start = time.monotonic()
        operator(host, "revoke", "--token-file", host.root / "global")
        revoked = await interrupted(doomed, start)
    finally:
        await asyncio.to_thread(host.start)
    await expect("PermissionDenied", public.stats())
    assert (await other.wait_reclaimed(next_agent.batch_id)).destroyed == 1
    assert not await other.agents()
    await live.write(b"continued\n")
    await live.close_stdin()
    result = await live.collect()
    assert result.code == 0 and result.stdout == b"continued\n"
    await steady.stop()
    await private.delete()
    await other.delete()
    print(
        f"PASS  offline pool pause ({elapsed} ms), credential revocation ({revoked} ms), private VM unaffected"
    )


def main():
    args = options()
    with Host(args, slots=2, pool=False, target=2) as host:
        asyncio.run(replacement(host))
    with Host(args, slots=2, pool=False, target=2) as host:
        asyncio.run(stop_refill(host))
    with Host(args, slots=1, max_resets=1) as host:
        asyncio.run(rotation(host))
    with Host(args, slots=2, target=2) as host:
        asyncio.run(reset_fault(host))
    with Host(args, slots=2, target=2) as host:
        asyncio.run(maintenance(host))
    with Host(args, slots=1, target=1) as host:
        asyncio.run(low_space(host))
    if not args.dev:
        with Host(args, slots=2, target=1) as host:
            asyncio.run(emergency(host))


if __name__ == "__main__":
    main()
