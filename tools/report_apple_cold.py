#!/usr/bin/env python3
"""Pair cold VZ with managed GuardedHVF or a control VZ kernel. Standard library only."""

import argparse
import json
import math
import re
from pathlib import Path
from statistics import mean, median

from report_apple_bench import (
    COLD_PROOF,
    PAYLOAD_HASH,
    PHASES,
    require,
    validate_apple,
    vz_cold_parts,
)

NAMES = ("VZ", "GuardedHVF")
RESOURCES = dict(
    reuse="none",
    sharing="exclusive",
    network="none",
    vcpus=1,
    guest_memory="512MiB",
    isolation="microvm",
)


def guarded_parts(a):
    launch = {"BootVerify", "Launch"}
    connect = {"ConnectGuest", "ConnectQmp", "Greeting", "Capabilities", "Resume"}
    require(set(a) == launch | connect | COLD_PROOF | {"Ready"}, "unexpected HVF stages")
    require(all(type(t) is int and t >= 0 for t in a.values()), "bad HVF duration")
    return dict(
        verify_and_launch=sum(a[k] for k in launch) / 1000,
        connect_through_resume=sum(a[k] for k in connect) / 1000,
        ready=a["Ready"] / 1000,
        proof_and_pause=sum(a[k] for k in COLD_PROOF) / 1000,
    )


def clocks(row):
    spawn, command, reclaim = (row[key] for key in PHASES)
    require(
        all(
            type(t) in (int, float) and math.isfinite(t) and t > 0
            for t in (spawn, command, reclaim)
        ),
        "invalid duration",
    )
    return dict(
        spawn=spawn,
        execute=command,
        first_result=spawn + command,
        reclaim=reclaim,
        lifecycle=spawn + command + reclaim,
    )


def check_hashes(data, keys):
    for key in keys:
        require(re.fullmatch(r"[0-9a-f]{64}", data.get(key) or ""), f"invalid {key}")


def spawn_parts(name, row):
    stages = row["stages_us"]
    if name != "GuardedHVF":
        parts = vz_cold_parts(stages, detailed=True, layered=True)
        require(parts["callback_wait"] > 0, "missing start")
    else:
        parts = guarded_parts(stages)
    parts["other"] = row["spawn_ms"] - sum(parts.values())
    require(parts["other"] >= -0.001, "cold stages exceed spawn")
    return parts


def check_control(profiles):
    if "VZControl" not in profiles:
        return NAMES
    require(set(profiles) == {"VZ", "VZControl"}, "unexpected control")
    a, b = profiles["VZ"], profiles["VZControl"]
    require(
        a["kernel"] != b["kernel"]
        and all(
            a[k] == b[k] for k in ("apple_worker", "initrd", "runtime_layer", "apple_boot_seed")
        ),
        "kernel control must change only the kernel",
    )
    return ("VZ", "VZControl")


def validate(run):
    env = run["environment"]
    n = len(run["samples"])
    require(
        run.get("schema") == 1 and n in range(2, 13, 2) and len(run["warmups"]) == 1,
        "invalid cold run",
    )
    require(
        env["arch"] == "arm64"
        and env["host"].startswith("macOS-")
        and env["cpu"]
        and env["host_memory"] > 0
        and env["host_cpus"] > 0,
        "invalid host",
    )
    require(
        type(env["trace"]) is bool and type(env["baseline_first"]) is bool, "invalid trial flags"
    )
    require(
        env["mode"] == "none"
        and env["resources"] == RESOURCES
        and type(env["resources"]["vcpus"]) is int
        and env["reservation_mib"] == 768,
        "isolation or budget mismatch",
    )
    require(re.fullmatch(r"[0-9a-f]{40}", env["agentbox_base_commit"]), "missing source identity")
    check_hashes(env, ("command", "harness", "measurement_helper", "agentbox_binary"))
    names = check_control(env["profiles"])
    require(set(env["profiles"]) == set(run["audit"]) == set(names), "missing backend")
    for name in names:
        p = env["profiles"][name]
        require(
            p["agentbox_accel"] == ("apple" if name != "GuardedHVF" else "hvf-guarded"),
            "wrong backend",
        )
        require(
            p["dev"] is (name != "GuardedHVF")
            and p["cgroups"] is False
            and type(p["apple_boot_seed"]) is bool,
            "wrong deployment policy",
        )
        check_hashes(p, ("kernel", "initrd", "runtime_layer", "agentbox_policy"))
        if name != "GuardedHVF":
            check_hashes(p, ("apple_worker",))
        validate_apple(dict(p, schema=2, host_build=env["host_build"]), "none")
        history = run["audit"][name]
        require(
            all(
                type(history[k]) is int
                for k in (
                    "distinct_slots",
                    "reservations",
                    "group_changes",
                    "resets",
                    "final_slots",
                    "final_reserved_mib",
                )
            )
            and all(type(g) is int for g in history["generations"]),
            "invalid inventory counts",
        )
        require(
            history["distinct_slots"] == history["reservations"] == n + 1
            and history["generations"] == [0] * (n + 1)
            and history["group_changes"] == n,
            "cold slot history",
        )
        require(
            history["resets"] == history["final_slots"] == history["final_reserved_mib"] == 0,
            "cold inventory",
        )
        require(
            type(history["cpu_unknown_intervals"]) is int and history["cpu_unknown_intervals"] > 0,
            "missing CPU accounting caveat",
        )
    probe = run["warmups"][0]["VZ"]["probe"]
    fields = probe.split()
    require(
        len(fields) == 4
        and re.fullmatch(r"3\.\d+\.\d+", fields[0])
        and re.fullmatch(r"[0-9a-f]{64}", fields[1])
        and fields[2:] == ["65534", PAYLOAD_HASH],
        "invalid probe",
    )
    for i, pair in enumerate(run["warmups"] + run["samples"]):
        require(
            set(pair) == {"first", *names}
            and pair["first"] == names[(i + 1 + env["baseline_first"]) % 2],
            "wrong pair order",
        )
        for name in names:
            row = pair[name]
            require(row["probe"] == probe, "probe mismatch")
            require(
                set(row) == {"probe", *PHASES} | ({"stages_us"} if env["trace"] else set()),
                "trace mismatch",
            )
            clocks(row)
            if env["trace"]:
                spawn_parts(name, row)
    return {
        k: v for k, v in env.items() if k not in ("baseline_first", "load_before", "load_after")
    }, probe


def summarize(runs):
    require(runs, "missing run")
    require(
        len({json.dumps(r["samples"], sort_keys=True) for r in runs}) == len(runs),
        "duplicate cold run",
    )
    reference = validate(runs[0])
    for run in runs[1:]:
        require(validate(run) == reference, "incompatible cold runs")
    pairs = [p for run in runs for p in run["samples"]]
    names = check_control(reference[0]["profiles"])
    values = {k: [clocks(pair[k]) for pair in pairs] for k in names}
    result = dict(pairs=len(pairs), traced=reference[0]["trace"], median_ms={})
    for key in values["VZ"][0]:
        diffs = [a[key] - b[key] for a, b in zip(values["VZ"], values[names[1]], strict=True)]
        result["median_ms"][key] = {
            **{k: round(median(row[key] for row in v), 4) for k, v in values.items()},
            "paired_vz_minus_baseline": round(median(diffs), 4),
            "vz_wins": sum(d < 0 for d in diffs),
        }
    if result["traced"]:
        result["mean_spawn_parts_ms"] = {}
        for name in names:
            parts = [spawn_parts(name, pair[name]) for pair in pairs]
            result["mean_spawn_parts_ms"][name] = {
                key: round(mean(row[key] for row in parts), 4) for key in parts[0]
            }
        result["mean_vz_start_ms"] = {
            name: round(mean(p[name]["stages_us"]["FrameworkStart"] / 1000 for p in pairs), 4)
            for name in names
            if name != "GuardedHVF"
        }
    return result


def load(path):
    def distinct(pairs):
        result = dict(pairs)
        require(len(result) == len(pairs), "duplicate JSON field")
        return result

    return json.loads(path.read_text(), object_pairs_hook=distinct)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("files", nargs="+", type=Path)
    args = parser.parse_args()
    print(json.dumps(summarize([load(f) for f in args.files]), indent=2))
