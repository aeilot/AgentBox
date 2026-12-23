"""Short, sequential lifecycle comparison. Only temporary hosts, no tenant workloads."""

import asyncio
import json
import platform
import subprocess
import time

from harness import Host, options
from lifecycle import project, rows
from telemetry import percentiles

PROBE = """\
from pathlib import Path
for path in [Path("marker"), Path("/tmp/marker")]:
    assert not path.exists()
    path.write_bytes(b"x" * 131072)
print(Path("/etc/machine-id").read_text().strip())
"""


def elapsed(start):
    return round((time.monotonic() - start) * 1000, 3)


async def prepare(host, group, profile):
    start = time.monotonic()
    await group.prewarm(count=1, **profile)
    async with asyncio.timeout(60):
        while host.pool_status()["states"] != {"ready": 1}:  # noqa: ASYNC110
            await asyncio.sleep(0.02)
    return elapsed(start)


async def compare(host, mode, count):
    groups = [await project(host, name, allow=mode != "none") for name in ("one", "two")]
    profile = dict(host.profile, reuse=mode)
    warm = "prefer" if mode == "none" else "required"
    samples, identities = [], set()
    for i in range(count):
        group = groups[i % 2]
        sample = {}
        if mode == "fresh" or (mode == "global" and i == 0):
            sample["ready_wait_ms"] = await prepare(host, group, profile)

        start = time.monotonic()
        agent = await group.spawn("worker", warm=warm, **profile)
        sample["spawn_ms"] = elapsed(start)
        start = time.monotonic()
        result = await agent.run(["python3", "-c", PROBE])
        sample["command_ms"] = elapsed(start)
        assert result.code == 0 and len(result.stdout.strip()) == 32, result
        assert result.stdout not in identities
        identities.add(result.stdout)
        usage = (await group.stats())["usage"]
        assert usage["complete"] and usage["reserved_bytes"] == 768 << 20

        start = time.monotonic()
        await agent.stop()
        report = await group.wait_reclaimed(agent.batch_id)
        sample["reclaim_ms"] = elapsed(start)
        assert (report.reset_verified, report.destroyed) == ((1, 0) if mode == "global" else (0, 1))
        state = host.inspect()
        assert state["groups_mib"] == 0
        if mode == "fresh":
            # Background refill can start before the receipt arrives.
            assert state["slots"] in (0, 1)
        else:
            assert state["slots"] == int(mode == "global")
        assert state["reserved_mib"] == state["pool_mib"] == 768 * state["slots"]
        samples.append(sample)

    peak = max([(await group.stats())["usage"]["memory_peak_sampled_bytes"] for group in groups])
    for group in groups:
        await group.delete()
    bindings = rows(host, "bind")
    assert len(bindings) == count
    assert len({b["slot"] for b in bindings}) == (1 if mode == "global" else count)
    generations = list(range(count)) if mode == "global" else [0] * count
    assert [b["generation"] for b in bindings] == generations
    host.proc.terminate()
    assert host.proc.wait(30) == 0
    final = host.inspect()
    host.verify_history(final, empty=True)
    assert final["created"] == final["destroyed"] and final["slots"] == 0
    assert final["settled_cpu_us"]["unknown_intervals"] == 0
    summary = {}
    for field in samples[0]:
        values = [s[field] for s in samples if field in s]
        summary[field] = {
            "n": len(values),
            **{k: v for k, v in percentiles(values).items() if k != "p99"},
        }
    return dict(
        reuse=mode,
        completed=len(samples),
        unique_identities=len(identities),
        destroyed=final["destroyed"],
        verified_resets=final["reset_verified"],
        sampled_group_peak_bytes=peak,
        settled_cpu_us=final["settled_cpu_us"],
        summary=summary,
        samples=samples,
    )


def configure(p):
    p.add_argument(
        "--include-snapshot",
        action="store_true",
        help="also compare an experimental same-trust snapshot host",
    )


if __name__ == "__main__":
    args = options(configure)
    if args.dev or args.accel != "kvm" or not 2 <= args.rounds <= 20:
        raise SystemExit("requires a delegated Linux KVM host and 2–20 rounds per policy")
    modes = ["none", "fresh"]
    if args.include_snapshot:
        modes.append("global")
    qemu = subprocess.check_output([f"qemu-system-{args.arch}", "--version"], text=True)
    print(json.dumps(dict(arch=args.arch, kernel=platform.release(), qemu=qemu.splitlines()[0])))
    for mode in modes:
        with Host(args, slots=1, pool=mode == "global", target=int(mode == "fresh")) as host:
            report = asyncio.run(compare(host, mode, args.rounds))
            print(json.dumps(dict(guest=host.digest, **report), sort_keys=True), flush=True)
