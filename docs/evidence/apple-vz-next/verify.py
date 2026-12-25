#!/usr/bin/env python3
"""Check this short M4 study and recompute its tables without booting a VM."""

import sys
from pathlib import Path
from statistics import median

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[2] / "tools"))
import report_apple_batch as batch  # noqa: E402
import report_apple_cold as cold  # noqa: E402
import report_vz_service as service  # noqa: E402

# Candidate runs, then the same two artifacts with their roles exchanged.
TRIALS = {
    "worker-same-code": (("ab", "ba"), ()),
    "worker-label": (("ab", "ba"), ("ab", "ba")),
    "worker-target27": (("ab", "ba"), ("ab", "ba")),
    "daemon-overlap": (("ab", "ba"), ("ab", "ba")),
    "guest-bytecode": (("ab",), ("ba",)),
    "guest-sources": (("ab",), ("ba",)),
    "guest-both": (("ab", "ba"), ("ab", "ba")),
}
CHANGED = dict(worker="apple_worker", daemon="agentbox_binary", guest="guest")


def read(name):
    return cold.load(HERE / f"{name}.json")


def final_cold(pins, folder, guest):
    runs = [read(f"{folder}cold-{order}") for order in ("ab", "ba")]
    assert [r["environment"]["baseline_first"] for r in runs] == [False, True]
    for run in runs:
        env = run["environment"]
        vz, guard = (env["profiles"][k] for k in cold.NAMES)
        assert len(run["samples"]) == 12 and not env["trace"]
        assert env["agentbox_base_commit"] == pins["agentbox_base_commit"]
        assert env["agentbox_binary"] == pins["daemon"]
        assert (vz["apple_worker"], vz["guest"]) == (pins["worker"], guest)
        assert guard["hvf_backend_sha256"] == pins["guardedhvf"]
        assert guard["guest"] == pins["hvf_guest"]
        spawn = cold.summarize([run])["median_ms"]["spawn"]
        print("cold process", spawn["paired_vz_minus_baseline"], spawn["vz_wins"])
    for key, row in cold.summarize(runs)["median_ms"].items():
        print("cold", key, *row.values())
    return runs[0]["environment"]


def batches(reference, folder):
    for strategy in batch.STRATEGIES:
        runs = [read(f"{folder}{strategy}-{i}") for i in (1, 2)]
        out = batch.summarize(runs)
        for run in runs:
            env = run["environment"]
            assert env["agentbox_binary"] == reference["agentbox_binary"]
            for name, profile in env["profiles"].items():
                for key in ("guest", "apple_worker", "hvf_backend_sha256"):
                    assert profile[key] == reference["profiles"][name][key]
        for width, row in out["batches"].items():
            wall = {k: round(median(v), 2) for k, v in row["wall_ms"].items()}
            print(strategy, width, wall, row.get("vz_minus_baseline_ms"), row["ledger"])
            if strategy == "pool":
                assert not any(sum(hits) for hits in row["hits"].values())
        print(strategy, "handoff", out["handoff_ms"])


def trials(reference, pins):
    original = dict(
        worker=pins["worker"],
        daemon=pins["rebuilt_daemon"],
        guest=reference["profiles"]["VZ"]["guest"],
    )
    for name, (direct, swapped) in TRIALS.items():
        kind = name.split("-")[0]
        diffs = []
        for suffix, orders, sign in (("", direct, 1), ("-swapped", swapped, -1)):
            for order in orders:
                run = read(f"trials/{name}{suffix}-{order}")
                assert run["environment"]["baseline_first"] is (order == "ba")
                out = cold.summarize([run])
                assert out["comparison"] == kind and not out["traced"]
                other = cold.CONTROLS[kind][0]
                sides = [run["environment"]["profiles"][k][CHANGED[kind]] for k in ("VZ", other)]
                candidate, control = sides[::sign]
                assert candidate == pins["candidates"][name]
                if name == "guest-sources":
                    assert control == pins["candidates"]["guest-bytecode"]
                else:
                    assert control == original[kind]
                diffs.append(
                    [
                        tuple(
                            sign * (cold.clocks(p["VZ"])[k] - cold.clocks(p[other])[k])
                            for k in ("spawn", "first_result")
                        )
                        for p in run["samples"]
                    ]
                )
        pairs = [d for part in diffs for d in part]
        print(
            "trial",
            name,
            "by process",
            [round(median(d[0] for d in part), 2) for part in diffs],
            *(
                f"{label} {median(d[i] for d in pairs):+.2f} {sum(d[i] < 0 for d in pairs)}/{len(pairs)}"
                for i, label in enumerate(("spawn", "first"))
            ),
        )
    for name in ("original", "at-claim"):
        run = read(f"trials/pool-refill-{name}")
        want = pins["rebuilt_daemon"] if name == "original" else pins["candidates"]["pool-refill"]
        assert run["environment"]["agentbox_binary"] == want
        out = batch.summarize([run])
        print(name, out["handoff_ms"], [r["wall_ms"] for r in out["batches"].values()])


def startup(pins):
    data = read("service")
    env = data["environment"]
    assert env["guest"] == pins["original_guest"] and env["agentbox_binary"] == pins["daemon"]
    assert len(data["warmups"]) == 1 and len(data["samples"]) == 5
    print("service", service.summarize(data["samples"]))
    data = read("timeline")
    assert data["guest"] == pins["original_guest"] and len(data["launches"]) == 12
    rows = [r["at_ms"] for r in data["launches"]]
    for key in sorted(rows[0], key=lambda k: median(r[k] for r in rows)):
        print("timeline", key, round(median(r[key] for r in rows), 2))


if __name__ == "__main__":
    if not __debug__:
        sys.exit("Run with assertions enabled")
    builds = read("builds")
    print("== original guest")
    before = final_cold(builds, "original/", builds["original_guest"])
    batches(before, "original/")
    print("== changed guest")
    batches(final_cold(builds, "", builds["vz_guest"]), "")
    print("== one change at a time, candidate minus original")
    trials(before, builds)
    startup(builds)
