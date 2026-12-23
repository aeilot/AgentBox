"""Compete for host capacity without discarding more warm inventory than needed."""

import asyncio
import json
import time
from collections import defaultdict

from accounting import verify_cpu
from faults import eventually
from harness import Host, options
from lifecycle import expect, isolation, project, rows
from policies import operator
from telemetry import percentiles


async def borrow_one(host):
    owner, other = [await project(host, name) for name in ("private", "pooled")]
    await eventually(lambda: host.pool_status()["states"] == {"ready": 3})
    original = {p["slot"] for p in rows(host, "prepared")}
    assert len(original) == 3
    private = await owner.spawn("private", image=host.digest)
    retired = {p["slot"] for p in rows(host, "retiring")}
    assert len(original & retired) == 1, (
        f"retired {len(original & retired)} warm VMs for one private lease"
    )
    assert host.pool_status()["states"] == {"ready": 2}
    pair = await other.spawn_many(
        ["one", "two"], **dict(host.profile, reuse="fresh", warm="required")
    )
    assert {r["slot"] for r in rows(host, "bind")[-2:]} == original - retired
    await isolation([private, *pair], True)
    assert host.inspect()["groups_mib"] == 2304
    await asyncio.gather(*(a.stop() for a in [private, *pair]))
    for agent, count in [(private, 1), (pair[0], 2)]:
        report = await agent.group.wait_reclaimed(agent.batch_id)
        assert report.destroyed == count and not report.reset_verified
    await eventually(lambda: host.pool_status()["states"] == {"ready": 3})
    report = host.inspect()
    assert report["destroyed"] == 4 and report["created"] == 7 and report["pool_mib"] == 2304
    assert not rows(host, "quarantine")
    await owner.delete()
    await other.delete()
    print("PASS  one private admission retires one warm VM, the other two remain available")


# Ten leases from six principals compete for three physical reservations.
REQUESTS = (("warm", 3), ("private", 1), ("warm", 2), ("private", 2), ("warm", 1), ("warm", 1))


async def mixed(host, waves, snapshot):
    groups = [await project(host, f"team{i}") for i in range(len(REQUESTS))]
    pooled = dict(host.profile, reuse="global" if snapshot else "fresh", warm="required")
    times = defaultdict(list)
    expected = {}
    started = time.monotonic()
    identities, samples = set(), set()

    async def submit(group, kind, count):
        private = kind == "private"
        names = [f"role{i}" for i in range(count)]
        spec = {"image": host.digest} if private else pooled
        start = time.monotonic()
        agents = await group.spawn_many(names, **spec, timeout_s=30)
        times[kind].append((time.monotonic() - start) * 1000)
        assert [agent.name for agent in agents] == names
        assert len({agent.batch_id for agent in agents}) == 1
        for agent in agents:
            assert agent.id not in expected
            expected[agent.id] = (group.id, not private)
        for identity, sample in await isolation(agents, True):
            assert identity not in identities and sample not in samples
            identities.add(identity)
            samples.add(sample)
        await asyncio.gather(*(agent.stop() for agent in agents))
        receipt = await group.wait_reclaimed(agents[0].batch_id)
        resets = count if snapshot and not private else 0
        assert (receipt.reset_verified, receipt.destroyed) == (resets, count - resets), (
            wave,
            kind,
            count,
            receipt,
            rows(host, "quarantine")[-3:],
        )
        await expect("StaleLease", agents[0].exec(["id"]))

    for wave in range(1, waves + 1):
        await eventually(lambda: host.pool_status()["states"] == {"ready": 3})
        groups.append(groups.pop(0))
        await asyncio.gather(*(submit(g, *plan) for g, plan in zip(groups, REQUESTS, strict=True)))
        if wave % 10 == 0:
            print(f"Completed {wave}/{waves} waves, {len(samples)} leases", flush=True)
    await eventually(lambda: host.pool_status()["states"] == {"ready": 3})
    operator(host, "pool-pause")
    await eventually(lambda: not host.inspect()["slots"])
    totals = {}
    for group in groups:
        stats = await group.stats()
        assert stats["usage"]["reserved_bytes"] == 0
        totals[group.id] = stats["usage"]["cpu_us"]
        await group.delete()
    report = host.inspect()
    assert report["ledger"] == "ok" and report["reserved_mib"] == 0
    assert not host.verify_history(report, empty=True)["reset_blocked"]
    assert report["created"] == report["destroyed"]
    warm_count = sum(size for kind, size in REQUESTS if kind == "warm")
    assert report["reset_verified"] == (warm_count * waves if snapshot else 0)
    assert len(samples) == sum(size for _, size in REQUESTS) * waves
    inventory = {}
    events = host.audit()
    for row in events:
        event, data = row["kind"], row["details"]
        assert event not in ("batch_aborted", "quarantine"), row
        if event == "reserve":
            assert len(inventory) < 3 and data["slot"] not in inventory
            assert data["reusable"] == (snapshot and data["pooled"])
            inventory[data["slot"]] = data["pooled"]
        elif event == "bind":
            assert expected.pop(data["agent"]) == (data["group"], inventory[data["slot"]])
        elif event == "destroyed":
            del inventory[data["slot"]]
    assert not expected and not inventory
    enforced = (await host.client("team0").info())["enforced"]
    if enforced:
        verify_cpu(host, totals, events, reservations=report["created"])
    strategy = "snapshot" if snapshot else "replace"
    waits = {name: percentiles(values) for name, values in times.items()}
    summary = dict(
        strategy=strategy,
        waves=waves,
        leases=len(samples),
        enforced=enforced,
        wait_ms=waits,
        elapsed_s=round(time.monotonic() - started, 2),
        destroyed=report["destroyed"],
        resets=report["reset_verified"],
        cpu=report["settled_cpu_us"],
    )
    print("PASS  mixed contention", json.dumps(summary, sort_keys=True))


def arguments(parser):
    parser.add_argument("--waves", type=int, default=1)
    parser.add_argument("--strategy", choices=("snapshot", "replace", "both"), default="both")


if __name__ == "__main__":
    args = options(arguments)
    if not 1 <= args.waves <= 100:
        raise SystemExit("expected 1 to 100 waves")
    if args.strategy != "snapshot":
        with Host(args, slots=3, pool=False, target=3) as host:
            asyncio.run(borrow_one(host))
    strategies = ("snapshot", "replace") if args.strategy == "both" else (args.strategy,)
    for strategy in strategies:
        snapshot = strategy == "snapshot"
        with Host(args, slots=3, pool=snapshot, target=3) as host:
            asyncio.run(mixed(host, args.waves, snapshot))
