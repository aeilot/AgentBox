"""Time complete short batches, from an empty host to an empty host. See apple/README.md."""

import argparse
import asyncio
import json
import os
import platform
import sqlite3
import subprocess
import sys
import time
from collections import Counter
from contextlib import ExitStack, closing
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace

from apple_measure import host_metadata, probe, profile_metadata
from harness import ROOT, Host
from lifecycle import project

sys.path.insert(0, str(ROOT / "tools"))
from report_apple_batch import STRATEGIES, WIDTHS, backends, summarize  # noqa: E402


def operate(host, action):
    subprocess.run(
        [host.daemon, action, "--state-dir", host.db],
        check=True,
        timeout=10,
        stdout=subprocess.DEVNULL,
    )


def configure(args, stack):
    """One service per backend and, for snapshots, per reset limit."""
    mode, slots, _ = STRATEGIES[args.strategy]
    names = backends(args.strategy, args.comparison)
    snapshot, pool = args.strategy == "snapshot", args.strategy == "pool"
    services, configs = {}, {}
    for width in WIDTHS:
        for name in names:
            if not snapshot and width != WIDTHS[0]:
                services[width, name] = services[WIDTHS[0], name]
                continue
            native = name != "GuardedHVF"
            config = configs[name] = SimpleNamespace(
                daemon=args.control_daemon if name == "VZDaemonControl" else args.daemon,
                arch="aarch64",
                mode=mode,
                dev=native,
                cgroup_root=None,
                runtime_layer=True,
                worker=args.worker if native else None,
                accel="apple" if native else "hvf-guarded",
                apple_boot_seed=native and args.apple_boot_seed,
                image_dir=(args.vz_image if native else args.hvf_image).resolve(strict=True),
            )
            host = Host(
                config,
                slots=slots,
                pool=snapshot,
                target=int(pool),
                max_resets=width - 1 if snapshot else None,
            )
            if not native:
                host.args.append("--hvf-managed")
            if pool:
                # Without this the service would stock itself before the clock.
                host.db.mkdir(mode=0o700)
                operate(host, "pool-drain")
            services[width, name] = stack.enter_context(host)

    def identify():
        profiles, policies = {}, {}
        for (width, name), host in services.items():
            found = dict(guest=host.digest, **profile_metadata(host, configs[name]))
            if args.comparison == "daemon":
                binary = sha256(configs[name].daemon.read_bytes()).hexdigest()
                found["agentbox_binary"] = binary
            policies.setdefault(str(width), {})[name] = found["agentbox_policy"]
            first = profiles.setdefault(name, found)
            assert dict(found, agentbox_policy=first["agentbox_policy"]) == first
        return dict(
            host_metadata(args.daemon, Path(__file__)),
            comparison=args.comparison,
            profiles=profiles,
            policies=policies,
        )

    return services, identify


def reservations(host):
    """Count every charged slot without starting a process inside the clock."""
    uri = (host.db / "ledger.sqlite").as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        return db.execute("SELECT count(*) FROM slots").fetchone()[0]


def reconcile(host, after, wall_ms, strategy):
    """Settle the batch against its own ledger events, after the clock."""
    log = [row for row in host.audit() if row["seq"] > after]
    slots = {}
    for row in log:
        slots.setdefault(row["kind"], []).append(row["details"].get("slot"))
    bound = slots["bind"]
    # Each reservation appears once and is destroyed once, leased or not.
    for kind in ("reserve", "prepared", "destroyed"):
        assert len(set(slots[kind])) == len(slots[kind]), (kind, slots[kind])
        assert set(slots[kind]) == set(slots["reserve"]), (kind, slots)
    assert set(bound) <= set(slots["reserve"])
    binds = [row["details"] for row in log if row["kind"] == "bind"]
    assert all(row["reserved_mib"] == 768 and row["vcpus"] == 1 for row in binds)
    counts = Counter({kind: len(items) for kind, items in slots.items()})
    ready = {r["details"]["slot"]: r["ts_ms"] for r in log if r["kind"] == "prepared"}
    return dict(
        ledger=dict(
            reserved=counts["reserve"],
            prepared=counts["prepared"],
            bound=counts["bind"],
            resets=counts["reset_ok"],
            destroyed=counts["destroyed"],
            quarantined=counts["quarantine"],
            bound_slots=len(set(bound)),
            generations=[row["generation"] for row in binds],
            groups=len({row["group"] for row in binds}),
        ),
        ready_ms=[max(0, ready[s] - wall_ms) for s in bound] if strategy == "pool" else None,
    )


async def batch(host, groups, width, strategy):
    """No other backend, status command or audit runs until the host is empty."""
    empty_host(host)
    seen = max(row["seq"] for row in host.audit())
    profile = dict(host.profile, reuse=STRATEGIES[strategy][0])
    leases = []
    wall_ms = time.time_ns() // 1_000_000
    begin = time.perf_counter_ns()

    def now():
        return (time.perf_counter_ns() - begin) / 1e6

    if strategy == "pool":
        # Opening the pool and filling it belong to the batch.
        await asyncio.to_thread(operate, host, "pool-resume")
        await groups[0].prewarm(count=1, **profile)
    for i in range(width):
        group = groups[i % 2]
        ready = strategy == "pool" or (strategy == "snapshot" and i > 0)
        lease = dict(requested=now())
        vm = await group.spawn("probe", warm="required" if ready else "prefer", **profile)
        lease["spawned"] = now()
        command = await vm.run(["/usr/bin/python3", "-B", "-c", probe], timeout_s=20)
        lease["result"] = now()
        assert command.code == 0 and not command.stderr, command
        lease["probe"] = command.stdout.decode().strip()
        lease["stop"] = now()
        await vm.stop()
        receipt = await group.wait_reclaimed(vm.batch_id)
        lease["reclaimed"] = now()
        reset = int(strategy == "snapshot" and i < width - 1)
        assert (receipt.reset_verified, receipt.destroyed) == (reset, 1 - reset), receipt
        leases.append(lease)
    end = leases[-1]["reclaimed"]
    if strategy == "pool":
        # An unused replacement is still a VM. Wait for its teardown as well.
        await asyncio.to_thread(operate, host, "pool-drain")
        async with asyncio.timeout(30):
            while reservations(host):  # noqa: ASYNC110 - another process owns the ledger
                await asyncio.sleep(0.001)
        end = now()
    empty_host(host)
    return dict(leases=leases, end_ms=end, **reconcile(host, seen, wall_ms, strategy))


def empty_host(host):
    state = host.inspect()
    assert state["slots"] == state["reserved_mib"] == state["pool_mib"] == state["groups_mib"] == 0


async def trial(args, services, identify):
    identity = identify()
    mode, slots, _ = STRATEGIES[args.strategy]
    names = backends(args.strategy, args.comparison)
    warm = args.strategy != "none"
    groups = {
        host: [await project(host, g, allow=warm) for g in ("alpha", "beta")]
        for host in set(services.values())
    }
    resources = dict(services[WIDTHS[0], "VZ"].profile, reuse=mode)
    del resources["image"]
    env = dict(
        **identity,
        strategy=args.strategy,
        mode=mode,
        command=sha256(probe.encode()).hexdigest(),
        resources=resources,
        reservation_mib=768,
        host_slots=slots,
    )
    result = dict(schema=1, environment=env, warmups=[], samples=[], final={})
    orders = (names, names[::-1])
    plan = [(2, names)] + [
        (width, order) for width in WIDTHS for order in (orders[::-1] if args.reverse else orders)
    ]
    for i, (width, order) in enumerate(plan):
        if i == 1:
            env["load_before"] = os.getloadavg()
        turn = dict(width=width, first=order[0])
        for name in order:
            host = services[width, name]
            turn[name] = await batch(host, groups[host], width, args.strategy)
        result["samples" if i else "warmups"].append(turn)
    env["load_after"] = os.getloadavg()
    for host, name in {host: name for (_, name), host in services.items()}.items():
        final = host.inspect()
        report = host.verify_history(final, empty=True)
        result["final"].setdefault(name, Counter()).update(
            slots=final["slots"],
            reserved_mib=final["reserved_mib"],
            unknown_intervals=report["unknown_intervals"],
        )
        for group in groups[host]:
            await group.delete()
    assert identify() == identity, "an artifact changed during the run"
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("strategy", choices=tuple(STRATEGIES))
    parser.add_argument("--daemon", type=Path, default=ROOT / "target/release/agentboxd")
    parser.add_argument("--worker", required=True, type=Path)
    parser.add_argument("--vz-image", required=True, type=Path)
    other = parser.add_mutually_exclusive_group()
    other.add_argument("--hvf-image", type=Path)
    other.add_argument(
        "--control-daemon", type=Path, help="same VZ image and worker, different agentboxd"
    )
    parser.add_argument("--apple-boot-seed", action="store_true")
    parser.add_argument("--reverse", action="store_true", help="swap the order within each width")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if not __debug__ or platform.system() != "Darwin" or platform.machine() != "arm64":
        parser.error("run on Apple Silicon with Python assertions enabled")
    if (args.strategy == "snapshot") is bool(args.hvf_image or args.control_daemon):
        parser.error("choose one baseline, except that a snapshot cycle is VZ only")
    args.comparison = "daemon" if args.control_daemon else "guardedhvf"
    if args.output.exists():
        parser.error("refusing to overwrite an existing run")
    os.environ["AGENTBOX_TRACE_HVF"] = os.environ["AGENTBOX_TRACE_VZ"] = "0"
    with ExitStack() as stack:
        result = asyncio.run(trial(args, *configure(args, stack)))
    summary = summarize([result])
    with args.output.open("x") as output:
        print(json.dumps(result, indent=2), file=output)
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
