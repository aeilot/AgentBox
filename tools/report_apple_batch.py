#!/usr/bin/env python3
"""Summarize complete VZ batches against GuardedHVF or another daemon. Standard library only."""

import argparse
import json
import math
from itertools import pairwise
from pathlib import Path
from statistics import median

from report_apple_bench import require
from report_apple_cold import (
    CONTROLS,
    NAMES,
    RESOURCES,
    check_control,
    check_hashes,
    check_host,
    check_probe,
    check_profile,
    load,
)

WIDTHS = (2, 4, 8)
# Reuse policy, host slots and backends. Managed GuardedHVF never restores a
# VM, so the same-trust snapshot cycle has no baseline and its own table.
STRATEGIES = {
    "none": ("none", 1, NAMES),
    "pool": ("fresh", 2, NAMES),
    "snapshot": ("global", 1, NAMES[:1]),
}
BOUNDS = ("requested", "spawned", "result", "stop", "reclaimed")
COUNTS = ("reserved", "prepared", "bound", "resets", "destroyed", "quarantined", "bound_slots")


def backends(strategy, comparison="guardedhvf"):
    """VZ and its baseline. Archives without a comparison used GuardedHVF."""
    names = STRATEGIES[strategy][2]
    require(comparison in ("guardedhvf", "daemon"), "unknown comparison")
    if comparison == "daemon":
        require(len(names) == 2, "a snapshot cycle has no baseline")
        return NAMES[0], CONTROLS["daemon"][0]
    return names


def check_clock(run, width, probe):
    leases = run["leases"]
    require(len(leases) == width, "missing lease")
    last = 0
    for lease in leases:
        require(set(lease) == {*BOUNDS, "probe"} and lease["probe"] == probe, "probe mismatch")
        for key in BOUNDS:
            at = lease[key]
            require(type(at) in (int, float) and math.isfinite(at) and at > last, "clock order")
            last = at
    end = run["end_ms"]
    require(type(end) in (int, float) and math.isfinite(end) and end >= last, "clock order")


def check_ledger(run, strategy, width):
    """Account for every reservation of the batch, used or not."""
    book = run["ledger"]
    require(
        set(book) == {*COUNTS, "generations", "groups"}
        and all(type(book[k]) is int and book[k] >= 0 for k in (*COUNTS, "groups"))
        and all(type(g) is int for g in book["generations"]),
        "invalid ledger counts",
    )
    require(
        book["reserved"] == book["prepared"] == book["destroyed"]
        and book["bound"] == width
        and book["groups"] == 2
        and book["quarantined"] == 0,
        "unreconciled reservations",
    )
    if strategy == "snapshot":
        require(
            book["reserved"] == book["bound_slots"] == 1
            and book["resets"] == width - 1
            and book["generations"] == list(range(width)),
            "expected one VM with verified resets",
        )
    else:
        require(
            book["resets"] == 0
            and book["bound_slots"] == width
            and book["generations"] == [0] * width
            and (book["reserved"] >= width if strategy == "pool" else book["reserved"] == width),
            "expected a new VM for each lease",
        )
    ready = run["ready_ms"]
    if strategy != "pool":
        require(ready is None, "readiness belongs to a pool")
        return
    require(
        len(ready) == width
        and all(type(t) is int for t in ready)
        # The ledger has whole milliseconds. Allow one on each side.
        and all(
            0 <= t <= lease["spawned"] + 1 for t, lease in zip(ready, run["leases"], strict=True)
        ),
        "invalid readiness",
    )


def validate(run):
    env = run["environment"]
    require(run.get("schema") == 1 and env.get("strategy") in STRATEGIES, "invalid batch run")
    strategy = env["strategy"]
    mode, slots, _ = STRATEGIES[strategy]
    comparison = env.get("comparison", "guardedhvf")
    names = backends(strategy, comparison)
    check_host(env)
    require(
        env["mode"] == mode
        and env["resources"] == dict(RESOURCES, reuse=mode)
        and type(env["resources"]["vcpus"]) is int
        and env["reservation_mib"] == 768
        and env["host_slots"] == slots,
        "isolation or budget mismatch",
    )
    require(set(env["profiles"]) == set(run["final"]) == set(names), "wrong backends")
    if len(names) == 2:
        check_control(env["profiles"], comparison)
    if comparison == "daemon":
        require(
            env["profiles"]["VZ"]["agentbox_binary"] == env["agentbox_binary"],
            "daemon identity mismatch",
        )
    for name in names:
        check_profile(name, env, mode)
        final = run["final"][name]
        require(
            all(type(final[k]) is int for k in ("slots", "reserved_mib", "unknown_intervals"))
            and final["slots"] == final["reserved_mib"] == 0,
            "inventory remains",
        )
        require(final["unknown_intervals"] > 0, "missing CPU accounting caveat")
    # The reset limit is part of a policy, so a snapshot width has its own.
    require(set(env["policies"]) == {str(w) for w in WIDTHS}, "missing policy")
    for row in env["policies"].values():
        require(set(row) == set(names), "missing policy")
        check_hashes(row, names)
    probe = run["warmups"][0][names[0]]["leases"][0]["probe"] if run["warmups"] else ""
    check_probe(probe)
    require(len(run["warmups"]) == 1 and run["warmups"][0]["width"] == 2, "missing warmup")
    require(
        sorted((b["width"], b["first"]) for b in run["samples"])
        == sorted((w, first) for w in WIDTHS for first in (names[0], names[-1])),
        "each width needs both orders once",
    )
    for turn in run["warmups"] + run["samples"]:
        require(
            set(turn) == {"width", "first", *names} and turn["first"] in names, "wrong batch order"
        )
        for name in names:
            check_clock(turn[name], turn["width"], probe)
            check_ledger(turn[name], strategy, turn["width"])
    return {k: v for k, v in env.items() if k not in ("load_before", "load_after")}, probe


def handoffs(run):
    """From A's stop request to B's first correct result."""
    return [after["result"] - before["stop"] for before, after in pairwise(run["leases"])]


def inventory(runs):
    """Totals must agree between repeats, except for spares of a pool."""
    books = [r["ledger"] for r in runs]
    result = dict(
        vms=[b["reserved"] for b in books],
        destroyed=[b["destroyed"] for b in books],
        resets=[b["resets"] for b in books],
        unused=[b["reserved"] - b["bound_slots"] for b in books],
    )
    return {k: v[0] if len(set(v)) == 1 else v for k, v in result.items()}


def pool_waits(runs):
    out = dict(hits=[], miss_wait_ms=[], initial_stock_ms=[], drain_ms=[])
    for run in runs:
        leases = run["leases"]
        hit = [
            ready <= lease["requested"]
            for ready, lease in zip(run["ready_ms"], leases, strict=True)
        ]
        waits = [lease["spawned"] - lease["requested"] for lease in leases]
        out["hits"].append(sum(hit))
        # The first lease waits for the initial stock, which is listed alone.
        out["miss_wait_ms"].append(
            round(sum(w for w, h in zip(waits[1:], hit[1:], strict=True) if not h), 3)
        )
        out["initial_stock_ms"].append(leases[0]["spawned"])
        out["drain_ms"].append(round(run["end_ms"] - leases[-1]["reclaimed"], 3))
    return out


def summarize(runs):
    require(runs, "missing run")
    reference = validate(runs[0])
    for run in runs[1:]:
        require(validate(run) == reference, "incompatible batch runs")
    turns = [t for run in runs for t in run["samples"]]
    strategy = reference[0]["strategy"]
    comparison = reference[0].get("comparison", "guardedhvf")
    names = backends(strategy, comparison)
    copies = {json.dumps([t[k] for k in names], sort_keys=True) for t in turns}
    require(len(copies) == len(turns), "duplicate batch")
    result = dict(
        strategy=strategy, comparison=comparison, runs=len(runs), batches={}, handoff_ms={}
    )
    for width in WIDTHS:
        # Keep every batch in file order. Two or four are too few for a tail.
        chosen = [t for t in turns if t["width"] == width]
        row = dict(
            first=[t["first"] for t in chosen],
            wall_ms={k: [t[k]["end_ms"] for t in chosen] for k in names},
            ledger={k: inventory([t[k] for t in chosen]) for k in names},
        )
        if len(names) == 2:
            diffs = [round(t["VZ"]["end_ms"] - t[names[1]]["end_ms"], 3) for t in chosen]
            row.update(vz_minus_baseline_ms=diffs, vz_wins=sum(d < 0 for d in diffs))
        if strategy == "pool":
            waits = {k: pool_waits([t[k] for t in chosen]) for k in names}
            for key in waits[names[0]]:
                row[key] = {k: waits[k][key] for k in names}
        result["batches"][str(width)] = row
    for name in names:
        gaps = [gap for t in turns for gap in handoffs(t[name])]
        result["handoff_ms"][name] = dict(count=len(gaps), median=round(median(gaps), 3))
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("files", nargs="+", type=Path)
    args = parser.parse_args()
    print(json.dumps(summarize([load(f) for f in args.files]), indent=2))
