"""Check when a single-use pool replaces a claimed VM. Short, on a disposable real-VM host."""

import asyncio

from faults import eventually
from harness import Host, options
from lifecycle import project, rows

ROUNDS = 6
# The periodic pass runs every 250 ms. It cannot stay below this six times in a row by chance.
PROMPT_MS = 100


async def lease(host, group, hold_s):
    await eventually(lambda: host.pool_status()["states"] == {"ready": 1})
    agent = await group.spawn(
        "one", reuse="fresh", warm="required", image=host.digest, timeout_s=30
    )
    result = await agent.run(["sh", "-c", f"id -u; sleep {hold_s}"])
    assert result.code == 0 and result.stdout == b"65534\n", result
    await agent.stop()
    receipt = await group.wait_reclaimed(agent.batch_id)
    assert (receipt.reset_verified, receipt.destroyed) == (0, 1), receipt


def replay(host, capacity):
    """Return the delay from each claim to its replacement. Never exceed the capacity."""
    live, claimed, delays = set(), None, []
    for row in host.audit():
        kind, slot = row["kind"], row["details"].get("slot")
        assert kind not in ("quarantine", "batch_aborted"), row
        if kind == "reserve":
            live.add(slot)
            assert len(live) <= capacity, row
            if claimed:
                delays.append((row["ts_ms"] - claimed[0], claimed[1] in live))
                claimed = None
        elif kind == "bind":
            assert row["details"]["generation"] == 0
            claimed = (row["ts_ms"], slot)
        elif kind == "destroyed":
            live.remove(slot)
    return delays


async def exercise(host, capacity):
    group = await project(host, "refill")
    for _ in range(ROUNDS):
        await lease(host, group, 0.4)
    await eventually(lambda: host.pool_status()["states"] == {"ready": 1})
    await group.delete()
    slots = [row["slot"] for row in rows(host, "bind")]
    assert len(set(slots)) == ROUNDS
    delays = replay(host, capacity)
    assert len(delays) == ROUNDS
    host.proc.terminate()
    assert await asyncio.to_thread(host.proc.wait, 30) == 0
    host.verify_history(host.inspect(), empty=True)
    return delays


def main():
    args = options()
    with Host(args, slots=2, pool=False, target=1) as host:
        delays = asyncio.run(exercise(host, 2))
    # The old VM is still leased when its replacement gets its own reservation.
    assert all(leased and ms < PROMPT_MS for ms, leased in delays), delays
    print("PASS  spare capacity refills as the lease starts, ms:", [ms for ms, _ in delays])
    with Host(args, slots=1, pool=False, target=1) as host:
        delays = asyncio.run(exercise(host, 1))
    assert not any(leased for _, leased in delays), delays
    print("PASS  a full host waits for confirmed teardown before it refills")


if __name__ == "__main__":
    main()
