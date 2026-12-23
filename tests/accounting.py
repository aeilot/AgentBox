"""Hold one live stream while the other two reservations move between tenants."""

import asyncio
from collections import Counter, defaultdict

from harness import Host, options
from lifecycle import expect, isolation, project, read_exact, rows


async def check(host, groups, expected):
    inventory = host.inspect()
    assert inventory["ledger"] == "ok" and inventory["slots"] == inventory["created"] == 3
    assert inventory["groups_mib"] == sum(expected) * 768
    assert inventory["pool_mib"] == 2304 - inventory["groups_mib"]
    assert inventory["reserved_mib"] == 2304 and inventory["destroyed"] == 0
    for group, count in zip(groups, expected, strict=True):
        stats = await group.stats()
        assert stats["usage"]["reserved_bytes"] == count * 768 * 1048576
        assert stats["config"]["allocated_cpu"] == stats["leases"]["leased"] == count


def verify_cpu(host, totals, events, *, reservations):
    """Every pool end is the next tenant start and vice versa, per physical leaf."""
    ends = defaultdict(int)
    charges = Counter()
    active = {}
    pool = 0
    for row in events:
        event, d = row["kind"], row["details"]
        slot = d.get("slot")
        if event == "pool_cpu":
            assert slot not in active and d["cpu_start"] == ends[slot]
            assert d["cpu_end"] >= ends[slot] and d["cpu_end"] - ends[slot] == d["cpu_us"]
            ends[slot] = d["cpu_end"]
            pool += d["cpu_us"]
        elif event == "bind":
            assert slot not in active and d["cpu_start"] == ends[slot]
            active[slot] = (d["group"], d["agent"])
        elif event == "revoked":
            assert active.pop(slot) == (d["group"], d["agent"])
            assert d["cpu_end"] > ends[slot] and d["cpu_end"] - ends[slot] == d["cpu_us"]
            charges[d["group"]] += d["cpu_us"]
            ends[slot] = d["cpu_end"]
    assert len(ends) == reservations and not active and dict(charges) == totals
    assert sum(ends.values()) == sum(totals.values()) + pool
    assert host.inspect()["settled_cpu_us"] == {
        "groups": sum(totals.values()),
        "pool": pool,
        "unknown_intervals": 0,
    }
    print("PASS  all measured CPU intervals reconcile per VM, Group and host")


async def exercise(host):
    a, b, c = groups = [await project(host, user) for user in ("alpha", "beta", "gamma")]
    opts = dict(warm="required", **host.profile)
    await a.prewarm(count=3, **host.profile)
    steady = await b.spawn("steady", **opts)
    stream = await steady.exec(["cat"], timeout_s=90)
    await stream.write(b"before\n")
    assert await read_exact(stream.stdout, 7) == b"before\n"
    pair = await a.spawn_many(["one", "two"], **opts)
    await check(host, groups, [2, 1, 0])
    await isolation(pair, True)
    await pair[0].stop()
    await check(host, groups, [1, 1, 0])
    # One free slot is not an offer for half of a two-agent batch.
    await expect("PoolTimeout", c.spawn_many(["one", "two"], timeout_s=1, **opts))
    await check(host, groups, [1, 1, 0])
    await pair[1].stop()
    await check(host, groups, [0, 1, 0])
    assert (await a.wait_reclaimed(pair[0].batch_id)).reset_verified == 2
    await c.resize(memory=768)
    await expect("CapacityExceeded", c.spawn_many(["one", "two"], **opts))
    await c.resize(memory=1536)
    next_pair = await c.spawn_many(["one", "two"], **opts)
    await check(host, groups, [0, 1, 2])
    await isolation(next_pair, False)
    totals = {a.id: (await a.stats())["usage"]["cpu_us"]}
    await a.delete()
    await stream.write(b"uninterrupted\n")
    await stream.close_stdin()
    result = await stream.collect()
    assert result.code == 0 and result.stdout == b"uninterrupted\n"
    assert (await b.agent(steady.id)).id == steady.id
    await asyncio.gather(steady.stop(), *(agent.stop() for agent in next_pair))
    assert (await b.wait_reclaimed(steady.batch_id)).reset_verified == 1
    assert (await c.wait_reclaimed(next_pair[0].batch_id)).reset_verified == 2
    await check(host, [b, c], [0, 0])
    assert len(rows(host, "bind")) == len(rows(host, "reset_ok")) == 5
    print("PASS  partial return, quota denial, two VM transfers and one uninterrupted lease")
    if (await host.client("beta").info())["enforced"]:
        for group in (b, c):
            totals[group.id] = (await group.stats())["usage"]["cpu_us"]
        verify_cpu(host, totals, host.audit(), reservations=3)
    await b.delete()
    await c.delete()


if __name__ == "__main__":
    with Host(options()) as host:
        asyncio.run(exercise(host))
