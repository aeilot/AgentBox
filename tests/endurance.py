#!/usr/bin/env python3
"""Timed, fail-fast acceptance on a dedicated Linux KVM host. No synthetic or dev backend."""

import asyncio
import hashlib
import json
import os
import platform
import subprocess
import time
from datetime import datetime, timezone

from evidence import History
from faults import eventually
from harness import Host, options
from lifecycle import expect, project, read_exact
from policies import operator
from telemetry import Measurements

NAMES = ("coder", "reviewer", "tester")
PROBE = """
import hashlib, json, os, socket, sys
from pathlib import Path
assert os.getuid() == os.getgid() == 65534
assert not list(Path('/workspace').iterdir()) and not list(Path('/tmp').iterdir())
assert not os.access('/dev/vport0p1', os.R_OK | os.W_OK)
assert set(os.listdir('/sys/class/net')) <= {'lo'}
assert not any(k.startswith('AGENTBOX_') for k in os.environ)
identity = Path('/etc/machine-id').read_text().strip()
assert Path('/proc/sys/kernel/random/boot_id').read_text().strip().replace('-', '') == identity
assert socket.gethostname() == 'guest-' + identity[:12]
body = sys.stdin.buffer.read()
dirty = os.urandom(4096) * (256 * int(sys.argv[1]))
Path('marker').write_bytes(dirty[:2097152])
Path('/tmp/marker').write_bytes(body)
print(json.dumps([identity, os.urandom(32).hex(), hashlib.sha256(body).hexdigest()]))
sys.exit(int(sys.argv[2]))
"""


def utc():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def emit(event, **data):
    print(json.dumps({"event": event, **data}, sort_keys=True, separators=(",", ":")), flush=True)


def arguments(parser):
    parser.add_argument("--strategy", choices=("snapshot", "replace"), required=True)
    parser.add_argument("--seconds", type=int, required=True, help="minimum elapsed test duration")
    parser.add_argument("--min-rounds", type=int, default=4)
    parser.add_argument("--period-ms", type=int, default=0, help="minimum start-to-start interval")
    parser.add_argument("--handoff-every", type=int, default=100, help="0 disables daemon SIGKILL")
    parser.add_argument("--max-resets", type=int, default=1000, help="only for snapshot mode")
    parser.add_argument("--progress-s", type=int, default=300)


async def probe(agent, turn, role, expected, randoms):
    size = (4, 16, 32, 64)[(turn + role) % 4]
    payload = os.urandom(128 * 1024 if (turn + role) % 11 == 0 else 257)
    exit_code = 17 if role == 2 and turn % 19 == 0 else 0
    result = await agent.run(["python3", "-c", PROBE, str(size), str(exit_code)], stdin=payload)
    assert result.code == exit_code and not result.stderr, (
        turn,
        role,
        result.code,
        result.stderr[:300],
    )
    identity, sample, digest = json.loads(result.stdout)
    assert identity == expected[agent.id] and digest == hashlib.sha256(payload).hexdigest()
    assert len(sample) == 64 and sample not in randoms
    randoms.add(sample)


async def live_handoff(host, agent):
    key = f"stream-{agent.id}"
    stream = await agent.exec(["cat"], request_id=key)
    host.crash()
    try:
        payload = os.urandom(16384)
        await stream.write(payload)
        assert await read_exact(stream.stdout, len(payload)) == payload
    finally:
        await asyncio.to_thread(host.start)
    await stream.write(b"after")
    await stream.close_stdin()
    result = await stream.collect()
    assert result.code == 0 and result.stdout == b"after" and not result.stderr
    await expect("OutcomeUnknown", agent.exec(["cat"], request_id=key))


async def acquire(groups, turn, profile):
    # Disjoint cohorts alternate. Every reused physical reservation must
    # change principals even when the allocator changes its order.
    cohort = groups[turn % 2 :: 2]
    if turn % 4 < 2:
        group = cohort[(turn // 4) % len(cohort)]
        return await group.spawn_many(NAMES, **profile)
    return await asyncio.gather(
        *(g.spawn(name, **profile) for g, name in zip(cohort, NAMES, strict=True))
    )


async def release(agents, resets):
    batches = {a.batch_id: a.group for a in agents}
    await asyncio.gather(*(a.stop() for a in agents))
    receipts = await asyncio.gather(*(g.wait_reclaimed(b) for b, g in batches.items()))
    assert sum(r.reset_verified for r in receipts) == resets
    assert sum(r.destroyed for r in receipts) == len(agents) - resets


async def run(host, args, history):
    groups = [await project(host, f"team{i}") for i in range(6)]
    env = await host.client("team0").info()
    assert env["pool_strategy"] == args.strategy and env["accel"] == "kvm"
    assert (
        env["enforced"]
        and env["landlock_scoped"]
        and not env["dev"]
        and env["image"] == host.digest
    )
    qemu = await asyncio.to_thread(
        subprocess.check_output, [f"qemu-system-{args.arch}", "--version"], text=True
    )
    env.update(
        kernel=platform.release(),
        qemu=qemu.splitlines()[0],
        daemon_sha256=hashlib.sha256(host.daemon.read_bytes()).hexdigest(),
    )
    spec = dict(host.profile, reuse="global" if history.limit else "fresh", warm="required")
    for group in groups:
        await group.put("marker", group.id.encode())
    metrics = Measurements()
    await eventually(history.all_ready)
    history.inventory()
    metrics.sample(args.cgroup_root, host, history)
    start = time.monotonic()
    started = utc()
    emit("start", utc=started, duration_s=args.seconds, environment=env)
    progress = start + args.progress_s
    turn = restarts = saturations = 0
    previous = None
    randoms = set()
    while time.monotonic() - start < args.seconds:
        cycle = time.monotonic()
        agents = await acquire(groups, turn, spec)
        metrics.record("batch" if turn % 4 < 2 else "concurrent", cycle)
        expected = history.inventory(agents)
        if previous:
            await expect("StaleLease", previous.exec(["id"]))
        previous = agents[0]
        await asyncio.gather(
            *(probe(a, turn, role, expected, randoms) for role, a in enumerate(agents))
        )
        if turn % 50 == 2:
            other = groups[(turn + 1) % 2]
            await expect("PoolTimeout", other.spawn("extra", timeout_s=1, **spec))
            saturations += 1
        if args.handoff_every and (turn + 1) % args.handoff_every == 0:
            await live_handoff(host, agents[0])
            restarts += 1
            assert history.inventory(agents) == expected
        before_release = time.monotonic()
        resets = 3 if turn % (history.limit + 1) != history.limit else 0
        await release(agents, resets)
        metrics.record("stop_through_receipt", before_release)
        await eventually(history.all_ready)
        metrics.record("stop_through_refill", before_release)
        history.inventory()
        metrics.sample(args.cgroup_root, host, history)
        turn += 1
        metrics.record("cycle", cycle)
        now = time.monotonic()
        if now >= progress or turn == 1:
            status = host.pool_status()
            assert status["writer_locked"] and not status["storage_pressure"]
            assert status["states"] == {"ready": 3} and status["last_seq"] == history.seq
            assert status["pool_mib"] == status["reserved_mib"] == 2304
            emit(
                "checkpoint",
                elapsed_s=round(now - start, 1),
                rounds=turn,
                strategy=args.strategy,
                transfers=history.transfers,
                resets=history.events["reset_ok"],
                destroyed=history.events["destroyed"],
                restarts=restarts,
                resources=metrics.last,
            )
            progress = now + args.progress_s
        due = min(cycle + args.period_ms / 1000, start + args.seconds)
        if due > now:
            await asyncio.sleep(due - now)
    elapsed = time.monotonic() - start
    assert turn >= args.min_rounds, (turn, args.min_rounds)
    assert len(randoms) == turn * 3
    assert history.transfers == (turn - 1 - (turn - 1) // (history.limit + 1)) * 3
    assert history.events["reset_ok"] == (turn - turn // (history.limit + 1)) * 3
    for group in groups:
        assert await group.get("marker") == group.id.encode()
        stats = await group.stats()
        assert stats["usage"]["complete"] and stats["usage"]["reserved_bytes"] == 0
        assert stats["usage"]["cpu_us"] == history.charges[group.id]
        await group.delete()
    history.finalizing = True
    operator(host, "pool-pause")
    await eventually(history.empty)
    report = host.inspect()
    history.finish(report, turn, restarts)
    replay = host.verify_history(report, empty=True)
    assert replay["events"] == history.seq and not replay["reset_blocked"]
    assert replay["cross_group_transfers"] == history.transfers
    assert not list((host.db / "slots").iterdir()) and not list(args.cgroup_root.glob("abx-*"))
    return {
        "environment": env,
        "started_utc": started,
        "finished_utc": utc(),
        "elapsed_s": round(elapsed, 2),
        "strategy": args.strategy,
        "period_ms": args.period_ms,
        "max_resets": history.limit,
        "rounds": turn,
        "leases": turn * 3,
        "principals": 6,
        "daemon_restarts": restarts,
        "saturation_denials": saturations,
        "stale_denials": turn - 1,
        "same_vm_cross_group_transfers": history.transfers,
        "unique_random_samples": len(randoms),
        "audit_events": history.seq,
        "final": report,
        **metrics.summary(),
    }


def main():
    args = options(arguments)
    if args.dev or args.accel != "kvm" or not args.cgroup_root:
        raise SystemExit("requires native Linux KVM with delegated cgroup v2")
    if min(args.seconds, args.progress_s, args.max_resets) < 1 or args.min_rounds < 4:
        raise SystemExit("provide positive durations, a reset limit and a minimum of four rounds")
    if not 0 <= args.period_ms <= 60000 or args.handoff_every < 0:
        raise SystemExit("invalid period or handoff interval")
    limit = args.max_resets if args.strategy == "snapshot" else 0
    with Host(args, slots=3, pool=bool(limit), target=3, max_resets=limit) as host:
        with History(host.db / "ledger.sqlite", limit) as history:
            result = asyncio.run(run(host, args, history))
    emit("verified", **result)


if __name__ == "__main__":
    main()
