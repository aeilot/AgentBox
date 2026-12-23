"""Alternate two tenants on the same three VM processes, checking every handover."""

import asyncio
import json
import time
from statistics import median

from harness import Host, options
from lifecycle import project


async def cycle(host, groups, rounds):
    if not 2 <= rounds <= 10000:
        raise ValueError("rounds must be between 2 and 10000")
    await groups[0].prewarm(count=3, **host.profile)
    latencies, releases = [], []
    marker = """
import os, sys
from pathlib import Path
assert not os.path.exists("marker")
# Dirty memory and tmpfs; the next lease must start with fresh guest-visible state.
data = os.urandom(8192) * 256
Path("marker").write_bytes(data)
Path("/tmp/marker").write_text(sys.argv[1])
print(Path("/etc/machine-id").read_text().strip())
"""
    seen = set()
    for i in range(rounds):
        group = groups[i % 2]
        start = time.monotonic()
        agents = await group.spawn_many(["c", "r", "t"], warm="required", **host.profile)
        latencies.append(time.monotonic() - start)
        inventory = host.inspect()
        assert inventory["slots"] == inventory["states"]["leased"]["count"] == 3
        assert inventory["groups_mib"] == inventory["reserved_mib"] == 2304
        assert inventory["pool_mib"] == inventory["destroyed"] == 0
        results = await asyncio.gather(
            *(agent.run(["python3", "-c", marker, str(i)]) for agent in agents)
        )
        for result in results:
            assert result.code == 0 and len(result.stdout.strip()) == 32, result
            assert result.stdout not in seen
            seen.add(result.stdout)
        start = time.monotonic()
        await asyncio.gather(*(agent.stop() for agent in agents))
        report = await group.wait_reclaimed(agents[0].batch_id)
        assert report.reset_verified == 3 and not report.destroyed
        releases.append(time.monotonic() - start)
        inventory = host.inspect()
        assert inventory["slots"] == inventory["states"]["ready"]["count"] == 3
        assert inventory["pool_mib"] == inventory["reserved_mib"] == 2304
        assert inventory["groups_mib"] == 0 and inventory["reset_verified"] == (i + 1) * 3
        if (i + 1) % 10 == 0:
            print(f"Verified {i + 1} rounds", flush=True)
    audit = host.audit()
    creates = [row["details"] for row in audit if row["kind"] == "prepared"]
    assert len(creates) == 3
    for initial in creates:
        resets = [
            r["details"]["proof"]
            for r in audit
            if r["kind"] == "reset_ok" and r["details"]["slot"] == initial["slot"]
        ]
        assert [r["generation"] for r in resets] == list(range(1, rounds + 1))
        assert all(
            r["boot_id"] == initial["proof"]["boot_id"]
            and r["vm_pid"] == initial["proof"]["vm_pid"]
            and r["baseline_sha256"] == initial["proof"]["baseline_sha256"]
            for r in resets
        )
    info = await host.client("first").info()
    if info["enforced"]:
        assert inventory["settled_cpu_us"]["unknown_intervals"] == 0
    print(
        json.dumps(
            {
                "environment": info,
                "rounds": rounds,
                "inventory": inventory,
                "median_warm_batch_ms": round(1000 * median(latencies[1:]), 1),
                "median_stop_and_reset_ms": round(1000 * median(releases), 1),
            },
            sort_keys=True,
        )
    )
    for group in groups:
        await group.delete()


async def main(host, rounds):
    groups = [await project(host, name) for name in ["first", "second"]]
    await cycle(host, groups, rounds)


if __name__ == "__main__":
    args = options()
    with Host(args) as host:
        asyncio.run(main(host, args.rounds))
