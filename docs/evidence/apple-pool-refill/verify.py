#!/usr/bin/env python3
"""Check the paired pool refill trial and recompute its tables without booting a VM."""

import sys
from pathlib import Path
from statistics import median

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[2] / "tools"))
import report_apple_batch as batch  # noqa: E402

NEW = "e025e9fade85"
OLD = "f2e733c8fc35"
CONTROL = "VZDaemonControl"


def load(*names):
    return [batch.load(HERE / f"{name}.json") for name in names]


def binary(run, name):
    return run["environment"]["profiles"][name]["agentbox_binary"][:12]


def commands(run, name):
    """From a claimed VM to its first correct result."""
    return [
        lease["result"] - lease["spawned"]
        for turn in run["samples"]
        for lease in turn[name]["leases"]
    ]


def paired(strategy):
    """Both roles of the same two daemons. Differences are always new minus old."""
    prefix = "pool" if strategy == "pool" else "none"
    direct = load(f"{prefix}-1", f"{prefix}-2")
    swapped = load(f"{prefix}-swap-1", f"{prefix}-swap-2")
    for runs in (direct, swapped):
        assert batch.summarize(runs)["comparison"] == "daemon"
    walls, diffs, handoffs, runtimes = {}, {}, {}, {}
    for runs, new, old in ((direct, "VZ", CONTROL), (swapped, CONTROL, "VZ")):
        for run in runs:
            assert (binary(run, new), binary(run, old)) == (NEW, OLD)
            for turn in run["samples"]:
                pair = turn[new]["end_ms"], turn[old]["end_ms"]
                walls.setdefault(turn["width"], []).append(pair)
                diffs.setdefault(turn["width"], []).append(pair[0] - pair[1])
            for side, name in (("new", new), ("old", old)):
                for turn in run["samples"]:
                    handoffs.setdefault(side, []).extend(batch.handoffs(turn[name]))
                runtimes.setdefault(side, []).extend(commands(run, name))
    print(f"{strategy}: width, new ms, old ms, paired ms, new wins")
    for width in batch.WIDTHS:
        new, old = (median(side) for side in zip(*walls[width], strict=True))
        d = diffs[width]
        print(f"  {width} {new:8.1f} {old:8.1f} {median(d):+7.1f} {sum(x < 0 for x in d)}/{len(d)}")
    for label, values in (("handoff", handoffs), ("command", runtimes)):
        print(f"  {label} {median(values['new']):.1f} {median(values['old']):.1f}")
    return [x for d in diffs.values() for x in d]


def backends():
    print("pool: backend, width, new ms, old ms (separate runs)")
    runs = {k: load(f"hvf-{k}-1", f"hvf-{k}-2") for k in ("new", "old")}
    for key, pin in (("new", NEW), ("old", OLD)):
        assert batch.summarize(runs[key])["comparison"] == "guardedhvf"
        assert all(r["environment"]["agentbox_binary"][:12] == pin for r in runs[key])
    for name in batch.NAMES:
        for width in batch.WIDTHS:
            new, old = (
                median(
                    t[name]["end_ms"] for r in runs[k] for t in r["samples"] if t["width"] == width
                )
                for k in ("new", "old")
            )
            print(f"  {name} {width} {new:.1f} {old:.1f}")


def main():
    pool = paired("pool")
    assert len(pool) == 24 and max(pool) < 0
    none = paired("none")
    assert len(none) == 24 and 8 <= sum(x < 0 for x in none) <= 16
    backends()


if __name__ == "__main__":
    main()
