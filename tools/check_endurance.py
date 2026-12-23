#!/usr/bin/env python3
"""Recheck one complete JSONL measurement against an independently selected test plan."""

import argparse
import hashlib
import json
import math
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path


@dataclass(frozen=True)
class Plan:
    arch: str
    seconds: int
    minimum_rounds: int
    period_ms: int
    progress_s: int
    restart_every: int
    reset_limit: int
    policy: str | None = None


# Do not infer the requested duration, sample floor or rotation policy from the report.
PLANS = {
    "ci45": Plan("x86_64", 45, 4, 0, 15, 4, 3),
    "arm45": Plan("aarch64", 45, 4, 0, 15, 4, 3),
    "linux30m-snapshot": Plan("x86_64", 1800, 300, 0, 60, 50, 1, "snapshot"),
    "linux4h-rotation": Plan("x86_64", 14400, 1200, 0, 300, 250, 1, "snapshot"),
    "linux4h": Plan("x86_64", 14400, 1200, 0, 300, 250, 250),
    "arm30m-snapshot": Plan("aarch64", 1800, 180, 3900, 60, 50, 1, "snapshot"),
    "arm4h-snapshot": Plan("aarch64", 14400, 3000, 3000, 300, 250, 250, "snapshot"),
    "arm3h-replace": Plan("aarch64", 10800, 1350, 5500, 300, 250, 0, "replace"),
    "arm20h-snapshot": Plan("aarch64", 72000, 11500, 4750, 300, 500, 1000, "snapshot"),
    "arm20h-replace": Plan("aarch64", 72000, 7500, 7300, 300, 0, 0, "replace"),
}
RESOURCES = {
    "daemon_fds",
    "daemon_rss_kib",
    "shim_fds",
    "shim_rss_kib",
    "vmm_fds",
    "vmm_rss_kib",
    "ledger_kib",
    "slots_memory_kib",
}


def require(ok, message):
    if not ok:
        raise ValueError(message)


def utc(value):
    moment = datetime.fromisoformat(value)
    require(moment.utcoffset() == timedelta(0), "expected a UTC timestamp")
    return moment


def unsigned(value):
    return type(value) is int and value >= 0


def counts(record, keys):
    for key in keys:
        require(unsigned(record[key]), f"invalid count for {key}")


def finite(value):
    return type(value) in (int, float) and math.isfinite(value) and value >= 0


def resources(report, checkpoints):
    samples = report["ready_resources"]
    first, peak = samples["first"], samples["peak"]
    for sample in [first, samples["last"], peak, *(row["resources"] for row in checkpoints)]:
        require(sample.keys() == RESOURCES, "invalid resource sample")
        for key, value in sample.items():
            require(unsigned(value) and 0 < value <= peak[key], f"invalid {key} range")
    budgets = {
        "daemon_fds": 8,
        "shim_fds": 12,
        "vmm_fds": 12,
        "daemon_rss_kib": 65536,
        "shim_rss_kib": 65536,
    }
    for key, growth in budgets.items():
        require(peak[key] - first[key] <= growth, f"{key} growth budget exceeded")
    latencies = report["latency_ms"]
    for name in ("batch", "concurrent", "cycle", "stop_through_receipt", "stop_through_refill"):
        values = [latencies[name][key] for key in ("p50", "p95", "p99", "max")]
        require(
            all(map(finite, values)) and values == sorted(values), f"invalid {name} percentiles"
        )
    for key in ("p50", "p95", "p99", "max"):
        require(
            latencies["stop_through_receipt"][key]
            <= latencies["stop_through_refill"][key]
            <= latencies["cycle"][key],
            f"invalid recovery timing at {key}",
        )


def handovers(n, limit):
    # A rotation takes place on the lease following the Nth successful reset.
    return 3 * (n - n // (limit + 1))


def verify_counts(item, plan, strategy, terminal=False):
    n = item["rounds"]
    limit = plan.reset_limit if strategy == "snapshot" else 0
    require(unsigned(n) and n >= 1 and item["strategy"] == strategy, "invalid round or policy")
    expected = handovers(n, limit)
    transfers = handovers(n - 1, limit)
    restarts = n // plan.restart_every if plan.restart_every else 0
    if terminal:
        final = item["final"]
        counts(
            item,
            (
                "max_resets",
                "period_ms",
                "daemon_restarts",
                "same_vm_cross_group_transfers",
                "leases",
                "unique_random_samples",
                "principals",
                "stale_denials",
                "saturation_denials",
                "audit_events",
            ),
        )
        counts(
            final,
            (
                "reset_verified",
                "created",
                "destroyed",
                "slots",
                "pooled_slots",
                "snapshot_slots",
                "reserved_mib",
                "groups_mib",
                "pool_mib",
            ),
        )
        counts(final["settled_cpu_us"], ("unknown_intervals", "groups", "pool"))
        require(
            item["max_resets"] == limit and item["period_ms"] == plan.period_ms, "plan mismatch"
        )
        require(item["daemon_restarts"] == restarts, "missing control-plane restart")
        require(item["same_vm_cross_group_transfers"] == transfers, "invalid cross-group count")
        require(item["leases"] == item["unique_random_samples"] == 3 * n, "lease sample count")
        require(item["principals"] == 6 and item["stale_denials"] == n - 1, "stale lease checks")
        require(item["saturation_denials"] == (n + 47) // 50, "saturation checks")
        require(item["audit_events"] >= 3 * n * 5, "insufficient audit events")
        require(final["reset_verified"] == expected, "invalid reset count")
        require(final["created"] == final["destroyed"] == 3 * n - expected + 3, "rotation count")
        require(final["ledger"] == "ok" and final["pool_paused"] is True, "missing final fence")
        require(
            final["states"] == {}
            and all(
                final[k] == 0
                for k in (
                    "slots",
                    "pooled_slots",
                    "snapshot_slots",
                    "reserved_mib",
                    "groups_mib",
                    "pool_mib",
                )
            ),
            "residual inventory or charges",
        )
        cpu = final["settled_cpu_us"]
        require(
            cpu["unknown_intervals"] == 0 and cpu["groups"] > 0 and cpu["pool"] > 0,
            "incomplete CPU accounting",
        )
    else:
        counts(item, ("restarts", "transfers", "resets", "destroyed"))
        require(item["restarts"] == restarts, "checkpoint restart count")
        require(
            item["transfers"] == transfers and item["resets"] == expected, "checkpoint handovers"
        )
        require(item["destroyed"] == 3 * n - expected, "checkpoint rotation count")


def verify(events, plan, strategy):
    require(
        len(events) >= 3 and events[0]["event"] == "start" and events[-1]["event"] == "verified",
        "expected a complete run",
    )
    start, *checkpoints, report = events
    require(strategy in ("snapshot", "replace") and plan.policy in (None, strategy), "wrong policy")
    require(plan.reset_limit or strategy == "replace", "snapshot plan needs a rotation limit")
    env = report["environment"]
    counts(start, ("duration_s",))
    require(start["environment"] == env and start["duration_s"] == plan.seconds, "start mismatch")
    require(env["arch"] == plan.arch and env["pool_strategy"] == strategy, "unexpected environment")
    require(
        env["accel"] == "kvm"
        and env["dev"] is False
        and isinstance(env["kernel"], str)
        and env["kernel"]
        and isinstance(env["qemu"], str)
        and env["qemu"].startswith("QEMU emulator version ")
        and env["slot_memory_mib"] == 768
        and all(env[k] is True for k in ("landlock_scoped", "global", "enforced")),
        "missing Linux KVM enforcement",
    )
    require(
        re.fullmatch(r"sha256:[0-9a-f]{64}", env["image"])
        and re.fullmatch(r"[0-9a-f]{64}", env["daemon_sha256"]),
        "missing build identity",
    )
    require(start["utc"] == report["started_utc"], "report for another run")
    wall = (utc(report["finished_utc"]) - utc(start["utc"])).total_seconds()
    elapsed = report["elapsed_s"]
    require(finite(elapsed) and plan.seconds <= elapsed <= wall + 2, "incomplete duration")
    require(elapsed + 0.1 >= (report["rounds"] - 1) * plan.period_ms / 1000, "invalid pacing")
    require(report["rounds"] >= plan.minimum_rounds, "sample floor not reached")
    verify_counts(report, plan, strategy, terminal=True)
    require(all(row["event"] == "checkpoint" for row in checkpoints), "unexpected event")
    resources(report, checkpoints)
    gap = plan.progress_s + report["latency_ms"]["cycle"]["max"] / 1000 + plan.period_ms / 1000 + 1
    previous_time = previous_round = 0
    require(checkpoints[0]["rounds"] == 1, "missing first checkpoint")
    for row in checkpoints:
        verify_counts(row, plan, strategy)
        require(previous_round < row["rounds"] <= report["rounds"], "out-of-order round")
        current = row["elapsed_s"]
        require(finite(current) and 0 < current - previous_time <= gap, "checkpoint gap")
        if previous_round:
            require(current - previous_time >= plan.progress_s - 0.1, "premature checkpoint")
        if plan.period_ms:
            require(current + 0.1 >= (row["rounds"] - 1) * plan.period_ms / 1000, "invalid pacing")
        previous_time, previous_round = current, row["rounds"]
    require(-0.1 <= elapsed - previous_time <= gap, "missing final interval")
    return report


def verify_file(log, plan, strategy):
    with log.open() as stream:
        return verify([json.loads(line) for line in stream], plan, strategy)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("log", type=Path)
    parser.add_argument("--plan", choices=PLANS, required=True)
    parser.add_argument("--strategy", choices=("replace", "snapshot"), required=True)
    parser.add_argument("--daemon", type=Path, help="check the measured executable's digest")
    parser.add_argument("--image-file", type=Path, help="check the measured image digest")
    args = parser.parse_args()
    try:
        report = verify_file(args.log, PLANS[args.plan], args.strategy)
        env = report["environment"]
        if args.daemon:
            digest = hashlib.sha256(args.daemon.read_bytes()).hexdigest()
            require(digest == env["daemon_sha256"], "daemon digest mismatch")
        if args.image_file:
            require(args.image_file.read_text().strip() == env["image"], "guest digest mismatch")
    except (ValueError, KeyError, TypeError, OSError, IndexError, OverflowError) as error:
        parser.error(f"invalid evidence ({error})")
    print(
        f"PASS  {args.plan} {args.strategy}, {report['rounds']} rounds, "
        f"{report['leases']} leases, {report['elapsed_s']} s"
    )


if __name__ == "__main__":
    main()
