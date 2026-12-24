#!/usr/bin/env python3
"""Verify and summarize paired Apple benchmark JSON without external packages."""

import argparse
import json
import math
import re
from hashlib import sha256
from pathlib import Path
from statistics import mean, median

NAMES = ("AgentBox", "BoxLite")
PHASES = ("spawn_ms", "execute_ms", "reclaim_ms")
PAYLOAD_HASH = sha256(bytes(range(256)) * 512).hexdigest()


def require(condition, message):
    if not condition:
        raise ValueError(message)


def validate_apple(env, mode):
    accel = env.get("agentbox_accel", "apple")
    require(accel in ("apple", "hvf-guarded"), "unknown AgentBox accelerator")
    current = env.get("schema") == 2
    require(current or "schema" not in env, "unknown evidence schema")
    seeded = env.get("apple_boot_seed", False)
    require(type(seeded) is bool, "invalid boot seed flag")
    if seeded:
        require(
            current
            and accel == "apple"
            and all(
                re.fullmatch(r"[0-9a-f]{64}", env.get(k) or "")
                for k in ("apple_worker", "runtime_layer", "kernel", "initrd")
            ),
            "boot seed requires pinned native VZ artifacts",
        )
    if current:
        require(
            env.get("hvf_managed") is (accel == "hvf-guarded" and mode in ("none", "fresh"))
            and re.fullmatch(r"[A-Za-z0-9]+", env.get("host_build") or ""),
            "wrong host policy or OS build",
        )
    if accel == "hvf-guarded":
        require(env.get("apple_worker") is None, "ambiguous VMM")
        for key in ("qemu_sha256", "hvf_policy_sha256"):
            require(re.fullmatch(r"[0-9a-f]{64}", env.get(key) or ""), "missing HVF identity")
        # Historical, in-daemon measurements predate both protocol-1 fields.
        if current or "hvf_backend" in env or "hvf_backend_sha256" in env:
            backend = env.get("hvf_backend")
            require(isinstance(backend, dict), "missing GuardedHVF report")
            require(
                type(backend.get("protocol")) is int
                and backend["protocol"] == 1
                and re.fullmatch(r"[A-Za-z0-9.+-]{1,64}", backend.get("version") or "")
                and type(backend.get("libraries")) is int
                and 0 <= backend["libraries"] <= 96
                and backend.get("confinement") == "seatbelt-v1"
                and backend.get("probes_passed") is True
                and backend.get("qemu_sha256") == env["qemu_sha256"]
                and backend.get("policy_sha256") == env["hvf_policy_sha256"]
                and re.fullmatch(r"[0-9a-f]{64}", backend.get("runtime_sha256") or "")
                and re.fullmatch(r"[0-9a-f]{64}", env.get("hvf_backend_sha256") or ""),
                "GuardedHVF admission mismatch",
            )
    else:
        require(
            not env.get("hvf_backend") and not env.get("hvf_backend_sha256"), "ambiguous backend"
        )
        require(not env.get("qemu_sha256") and not env.get("hvf_policy_sha256"), "ambiguous VMM")
    image = "sha256:" + sha256(f"{env['kernel']}:{env['initrd']}".encode()).hexdigest()
    if layer := env.get("runtime_layer"):
        image = "sha256:" + sha256(f"apple-squashfs-v1:{image}:{layer}".encode()).hexdigest()
    require(image == env["guest"], "guest identity mismatch")


def validate(run):
    env, samples = run["environment"], run["samples"]
    mode, n = env["mode"], len(samples)
    require(mode in ("cycle", "none", "fresh", "global"), "unknown mode")
    require(n > 0 and len(run["warmups"]) == 1, "unexpected sample count")
    require(
        "sharing" in env and "network" in env,
        "missing isolation evidence. For original Containerization files use --archive-timings",
    )
    require(env["sharing"] == "exclusive" and env["network"] == "none", "isolation mismatch")
    require((env["vcpus"], env["guest_memory"]) == (1, "512MiB"), "resource mismatch")
    require(env["boxlite_vmm"] == "libkrun", "unexpected baseline VMM")
    validate_apple(env, mode)
    width = env["leases_per_turn"]
    require(type(width) is int and width > 0, "invalid turn length")
    contiguous = env.get("contiguous", False)
    offset = env.get("boxlite_first", False)
    require(type(contiguous) is bool and type(offset) is bool, "invalid trial settings")
    if contiguous:
        require(width == n and mode in ("cycle", "none"), "batch must run from empty to empty")
        require(set(env.get("wall_ms", {})) == set(NAMES), "missing batch clock")
        checks = env.get("boxlite_inspect_ms", [])
        require(len(checks) == n and all(math.isfinite(t) and t >= 0 for t in checks), "inspection")
    else:
        require("wall_ms" not in env and width in (1, 2) and n % width == 0, "incomplete turn")
    require(
        env["first_per_turn"] == [NAMES[(i + offset) % 2] for i in range(n // width)],
        "unexpected backend order",
    )
    source = env["boxlite_source"]
    require(source in ("create", "clone", "clone-restore", "snapshot"), "unknown BoxLite source")
    if source != "create":
        require(mode == "cycle", "unaccounted seed VM")
    if "boxlite_starting_boxes" in env or "boxlite_final_boxes" in env:
        require(env.get("boxlite_starting_boxes") == env.get("boxlite_final_boxes") == 0, "boxes")
    seed_ms = 0
    if source in ("clone", "clone-restore"):
        seed_ms = env["boxlite_seed_create_stop_ms"]
        require(0 < seed_ms <= samples[0]["BoxLite"]["spawn_ms"], "seed")
        require(0 < env["boxlite_seed_remove_ms"] <= samples[-1]["BoxLite"]["reclaim_ms"], "seed")
    if source in ("clone-restore", "snapshot"):
        snapshot_ms = env["boxlite_snapshot_ms"]
        require(
            0 < snapshot_ms and seed_ms + snapshot_ms <= samples[0]["BoxLite"]["spawn_ms"] + 0.002,
            "unaccounted snapshot creation",
        )
        restores = env["boxlite_restores_ms"]
        require(len(restores) == n - 1, "restore count")
        if source == "snapshot":
            phases, field = samples[:-1], "reclaim_ms"
        else:
            phases, field = samples[1:], "spawn_ms"
        for duration, pair in zip(restores, phases, strict=True):
            require(0 < duration <= pair["BoxLite"][field] + 0.001, "restore outside phase")
    slots = int(mode in ("global", "fresh"))
    require(
        env["starting_slots"] == slots and env["starting_reserved_mib"] == 768 * slots,
        "starting inventory",
    )
    require(env["group_changes"] == n - 1, "missing Group handoff")
    require(
        env["measured_slot_count"] == (1 if mode in ("global", "cycle") else n),
        "unexpected slot replacement",
    )
    require(env["final_slots"] == slots and env["final_reserved_mib"] == 768 * slots, "inventory")
    require((env["initial_prepare_ms"] > 0) == bool(slots), "unaccounted preparation")
    if mode == "cycle":
        require(n >= 2 and env["initial_prepare_ms"] == 0, "cycle must start empty")
        generations, resets = list(range(n)), n - 1
    elif mode == "global":
        generations, resets = list(range(1, n + 1)), n + 1
    else:
        generations, resets = [0] * n, 0
    require(env["measured_generations"] == generations, "unexpected generation history")
    require(env["verified_resets_including_warmup"] == resets, "reset count")
    validate_pairs(run, width)
    if contiguous:
        for name in NAMES:
            wall = env["wall_ms"][name]
            rows = [pair[name] for pair in samples]
            audit = sum(checks) if name == "BoxLite" else 0
            phases = sum(row[k] for row in rows for k in PHASES)
            chained = rows[0]["spawn_ms"] + rows[0]["execute_ms"] + rows[-1]["reclaim_ms"]
            chained += sum(row["handoff_ms"] for row in rows[1:])
            # Allow independently rounded microseconds on all timestamps.
            require(
                math.isfinite(wall)
                and wall > audit
                and wall + 0.003 * n >= max(phases, chained) + audit,
                "batch clock omits work",
            )


def validate_pairs(run, width):
    samples = run["samples"]
    warmup = run["warmups"][0]
    probe = warmup["AgentBox"]["probe"]
    parts = probe.split()
    require(
        warmup["BoxLite"]["probe"] == probe
        and len(parts) == 4
        and re.fullmatch(r"[0-9a-f]{64}", parts[1])
        and parts[2:] == ["65534", PAYLOAD_HASH],
        "invalid warmup or probe",
    )
    for i, pair in enumerate(samples):
        require(set(pair) == set(NAMES), "missing member of pair")
        for name, row in pair.items():
            require(row["probe"] == probe, "workload result mismatch")
            require(all(math.isfinite(row[k]) and row[k] > 0 for k in PHASES), "invalid time")
            require(("handoff_ms" in row) == (i % width != 0), "incorrect handoff boundary")
            if "handoff_ms" in row:
                minimum = samples[i - 1][name]["reclaim_ms"] + row["spawn_ms"] + row["execute_ms"]
                # Four timestamps rounded independently to the nearest microsecond.
                require(
                    math.isfinite(row["handoff_ms"]) and row["handoff_ms"] + 0.002 >= minimum,
                    "handoff excludes teardown, spawn or execution",
                )


def archive_timings(run):
    """Read only the timings in the first Containerization experiment."""
    env, samples = run["environment"], run["samples"]
    mode = env["mode"]
    fields = {
        "host",
        "arch",
        "agentbox_base_commit",
        "agentbox_binary",
        "guest",
        "boxlite",
        "boxlite_oci",
        "apple_worker",
        "mode",
        "initial_prepare_ms",
        "boxlite_vmm",
    }
    if mode == "fresh":
        fields.add("refill_wait_ms")
    require(
        set(run) == {"environment", "samples", "warmups"}
        and set(env) == fields
        and mode in ("none", "fresh", "global")
        and len(samples) == 12
        and len(run["warmups"]) == 1,
        "expected an original Containerization timing archive",
    )
    validate_pairs(run, 1)
    report = dict(scope="timings_only", mode=mode, rounds=len(samples))
    for name in NAMES:
        rows = [pair[name] for pair in samples]
        report[name] = {
            **{f"median_{k}": median(row[k] for row in rows) for k in PHASES},
            "median_ms": median(sum(row[k] for k in PHASES) for row in rows),
        }
    if mode == "fresh":
        waits = env["refill_wait_ms"]
        require(
            len(waits) == 13 and all(math.isfinite(t) and t >= 0 for t in waits),
            "invalid refill waits",
        )
        report["median_refill_wait_ms"] = median(waits[1:])
    return report


def restore_timing(run):
    """Join nested worker timings to the same reset. Discard the warmup on both sides."""
    samples = run["samples"]
    require(run["environment"]["mode"] == "global", "trace requires a persistent slot")
    trace = run["apple_stages_us_including_warmup"]

    def intervals(stage):
        values = [duration / 1000 for name, duration in trace if name == stage]
        require(len(values) == len(samples) + 1, f"incomplete {stage} trace")
        require(all(math.isfinite(t) and t >= 0 for t in values), f"invalid {stage} time")
        return values[1:]

    load = intervals("Load")
    summary = dict(median_load_ms=median(load), median_digest_ms=median(intervals("Digest")))
    if any(name == "FrameworkRestore" for name, _ in trace):
        native, attach = intervals("FrameworkRestore"), intervals("PortAttach")
        reclaims = [p["AgentBox"]["reclaim_ms"] for p in samples]
        for total, outer, restore, port in zip(reclaims, load, native, attach, strict=True):
            require(
                restore > 0 and restore + port <= outer + 0.001 and outer <= total + 0.001,
                "invalid nested trace",
            )
        summary.update(
            median_framework_restore_ms=median(native),
            median_port_attach_ms=median(attach),
            median_reconnect_ms=median(intervals("Reconnect")),
            median_reclaim_outside_restore_ms=median(
                t - r for t, r in zip(reclaims, native, strict=True)
            ),
            framework_share_of_reclaim_pct=100 * sum(native) / sum(reclaims),
        )
    return {k: round(v, 4) for k, v in summary.items()}


VZ_START_DETAIL = {"FrameworkDispatch", "FrameworkSubmit", "FrameworkContinuation"}
COLD_PROOF = {"PrepareWrite", "Prepared", "ProbeWrite", "Probe", "VerifyWrite", "Verify", "Pause"}


def vz_cold_parts(a, *, detailed, layered):
    """Disjoint intervals in ms. A start callback does not attest guest readiness."""
    expected = {
        "BootVerify",
        "Launch",
        "ImageVerify",
        "Ready",
        "FrameworkConfigure",
        "FrameworkStart",
        *COLD_PROOF,
    }
    if detailed:
        expected.update(VZ_START_DETAIL)
        if layered:
            expected.add("FrameworkDisk")
    require(set(a) == expected, "unexpected cold stages")
    require(all(type(t) is int and t >= 0 for t in a.values()), "bad cold duration")
    extra = a["Ready"] - a["FrameworkConfigure"] - a["FrameworkStart"]
    require(extra >= 0, "invalid nested startup")
    parts = {
        "worker_and_launch": a["BootVerify"] + a["Launch"],
        "image_verify": a["ImageVerify"],
        "configure": a["FrameworkConfigure"],
        "start": a["FrameworkStart"],
        "remaining_ready": extra,
        "proof_and_pause": sum(a[k] for k in COLD_PROOF),
    }
    if detailed:
        # Compute residuals per VM before any aggregation. In particular, disk
        # setup belongs to configure and must not inflate the start interval.
        wait = parts.pop("start") - sum(a[k] for k in VZ_START_DETAIL)
        require(wait >= 0, "invalid nested VZ start")
        parts.update(
            dispatch=a["FrameworkDispatch"],
            submit=a["FrameworkSubmit"],
            callback_wait=wait,
            continuation=a["FrameworkContinuation"],
        )
        if layered:
            parts["disk"] = a["FrameworkDisk"]
            parts["configure_other"] = parts.pop("configure") - parts["disk"]
            require(parts["configure_other"] >= 0, "invalid nested disk setup")
    return {k: v / 1000 for k, v in parts.items()}


def cold_timing(run):
    """Split wall time per sample. Report means so the components add up."""
    env = run["environment"]
    require(
        env["mode"] == "none"
        and env.get("agentbox_accel") == "apple"
        and env["leases_per_turn"] == 1
        and not env.get("contiguous"),
        "trace requires individual cold VZ pairs",
    )
    trace = run["cold_stages_including_warmup"]
    require(len(trace) == len(run["samples"]) + 1, "incomplete cold trace")
    detailed = bool(VZ_START_DETAIL.intersection(trace[0]["AgentBox_us"]))
    box = {"stage_box_spawn_ms", "guest_boot_duration_ms", "stage_container_init_ms"}
    values = {name: [] for name in NAMES}
    for i, (pair, stages) in enumerate(zip(run["warmups"] + run["samples"], trace, strict=True)):
        a, b = stages["AgentBox_us"], stages["BoxLite_ms"]
        require(set(b) == box, "unexpected cold stages")
        require(all(type(t) is int and t >= 0 for t in b.values()), "bad cold duration")
        parts = {
            "AgentBox": vz_cold_parts(a, detailed=detailed, layered=bool(env.get("runtime_layer"))),
            "BoxLite": {
                "vmm_spawn": b["stage_box_spawn_ms"],
                "guest_connect": b["guest_boot_duration_ms"],
                "guest_init": b["stage_container_init_ms"],
            },
        }
        for name, phases in parts.items():
            phases["other"] = pair[name]["spawn_ms"] - sum(phases.values())
            require(phases["other"] >= -0.001, "cold stages exceed spawn")
            if i:
                values[name].append(phases)
    return {
        name: {key: round(mean(row[key] for row in rows), 4) for key in rows[0]}
        for name, rows in values.items()
    }


def summarize(run):
    validate(run)
    return _measurements(run)


def _measurements(run):
    samples, env = run["samples"], run["environment"]
    report = dict(mode=env["mode"], boxlite_source=env["boxlite_source"], rounds=len(samples))
    report["agentbox_accel"] = env.get("agentbox_accel", "apple")
    report["runtime_layer"] = bool(env.get("runtime_layer"))
    if "apple_boot_seed" in env:
        report["apple_boot_seed"] = env["apple_boot_seed"]
    if "cold_stages_including_warmup" in run:
        report["mean_cold_stages_ms"] = cold_timing(run)
    if "apple_stages_us_including_warmup" in run:
        report["trace"] = restore_timing(run)
    totals = {}
    for name in NAMES:
        rows = [p[name] for p in samples]
        times = totals[name] = [sum(r[k] for k in PHASES) for r in rows]
        handoffs = [r["handoff_ms"] for r in rows if "handoff_ms" in r]
        result = {f"median_{k}": median(r[k] for r in rows) for k in PHASES}
        result.update(
            median_ms=median(times),
            mean_ms=mean(times),
            sum_ms=sum(times),
            first_ms=times[0],
            last_ms=times[-1],
        )
        if handoffs:
            result["median_handoff_ms"] = median(handoffs)
        if env.get("contiguous"):
            result["wall_ms"] = env["wall_ms"][name]
        if env["mode"] == "cycle" and len(times) > 2:
            result["median_interior_ms"] = median(times[1:-1])
        if name == "BoxLite" and env.get("boxlite_restores_ms"):
            result["median_restore_ms"] = median(env["boxlite_restores_ms"])
        if env["mode"] == "fresh" and name == "AgentBox":
            # Entry zero is the excluded warmup. The measured wait is in
            # addition to the receipt and may overlap background work.
            waits = env["refill_wait_ms"][1:]
            require(len(waits) == len(times), "missing ready time")
            result["median_through_refill_ms"] = median(
                t + w for t, w in zip(times, waits, strict=True)
            )
        report[name] = {k: round(v, 3) for k, v in result.items()}
    left, right = totals["AgentBox"], totals["BoxLite"]
    report["agentbox_faster_pairs"] = sum(a < b for a, b in zip(left, right, strict=True))
    report["agentbox_time_saved_pct"] = round(100 * (1 - sum(left) / sum(right)), 2)
    if env["mode"] == "none":
        report["agentbox_median_saved_pct"] = round(100 * (1 - median(left) / median(right)), 2)
        report["agentbox_faster_spawns"] = sum(
            p["AgentBox"]["spawn_ms"] < p["BoxLite"]["spawn_ms"] for p in samples
        )
    if env["mode"] == "cycle" and env["boxlite_source"] == "create" and len(left) > 2:
        # A one-slot estimate for repeated independent BoxLite creates. The
        # first and last AgentBox leases have different boundaries. Only
        # report a crossover if it fits inside the observed generation cap.
        interior, cold = median(left[1:-1]), median(right)
        if interior < cold:
            report["modeled_first_cheaper_batch"] = next(
                (
                    n
                    for n in range(2, len(left) + 1)
                    if left[0] + (n - 2) * interior + left[-1] < n * cold
                ),
                None,
            )
    if env["leases_per_turn"] > 1:
        report["agentbox_faster_handoffs"] = sum(
            p["AgentBox"]["handoff_ms"] < p["BoxLite"]["handoff_ms"]
            for p in samples
            if "handoff_ms" in p["AgentBox"]
        )
    if env.get("contiguous"):
        # Do not penalize BoxLite for the SDK resource and VMM audit.
        net = env["wall_ms"]["BoxLite"] - sum(env["boxlite_inspect_ms"])
        report["BoxLite"]["wall_excluding_inspection_ms"] = round(net, 3)
        report["agentbox_wall_saved_pct"] = round(100 * (1 - env["wall_ms"]["AgentBox"] / net), 2)
    return report


def summarize_suite(runs):
    """Pool complete, matched experiments and keep each direction equally represented."""
    repeats, remainder = divmod(len(runs), 13)
    require(repeats and not remainder, "expected one cold comparison and twelve batches per suite")
    fixed = (
        "host",
        "cpu",
        "arch",
        "host_cpus",
        "host_memory",
        "agentbox_accel",
        "harness",
        "agentbox_binary",
        "apple_worker",
        "qemu_sha256",
        "hvf_policy_sha256",
        "guest",
        "kernel",
        "initrd",
        "command",
        "boxlite",
        "boxlite_oci",
    )
    reference = runs[0]["environment"]
    probe = runs[0]["warmups"][0]["AgentBox"]["probe"]
    trials = {}
    for run in runs:
        report = summarize(run)
        env = run["environment"]
        require(
            all(
                env.get(k) == reference.get(k)
                for k in (
                    "hvf_backend",
                    "hvf_backend_sha256",
                    "apple_boot_seed",
                    "schema",
                    "host_build",
                    "agentbox_base_commit",
                    "measurement_helper",
                )
            )
            and all(env[k] == reference[k] for k in fixed),
            "different hosts, images or binaries",
        )
        require(run["warmups"][0]["AgentBox"]["probe"] == probe, "different workload")
        require(env["boxlite_source"] == "create", "different BoxLite strategies")
        require(env["boxlite_starting_boxes"] == env["boxlite_final_boxes"] == 0, "inventory")
        key = (env["mode"], report["rounds"], env["boxlite_first"])
        matching = trials.setdefault(key, [])
        require(
            len(matching) < repeats
            and all(run["samples"] != prior["samples"] for prior, _ in matching),
            "duplicate trial",
        )
        if key == ("none", 12, False):
            require(not env["contiguous"] and env["leases_per_turn"] == 1, "invalid cold trial")
        else:
            require(env["contiguous"] and report["rounds"] in (2, 4, 8), "invalid full batch")
        matching.append((run, report))
    require(
        len(trials) == 13 and all(len(v) == repeats for v in trials.values()), "unbalanced trials"
    )
    cold = [run for run, _ in trials[("none", 12, False)]]
    require(len({r["environment"]["agentbox_policy"] for r in cold}) == 1, "cold policy changed")
    # Each run has already passed its own inventory and generation checks.
    # Pool samples directly. Averaging two medians would give a different answer.
    samples = [p for run in cold for p in run["samples"]]
    totals = _measurements(dict(environment=cold[0]["environment"], samples=samples))
    result = {"suites": repeats, "cold": totals, "batches": []}
    for n in (2, 4, 8):
        for mode in ("none", "cycle"):
            pair = [entry for reverse in (False, True) for entry in trials[(mode, n, reverse)]]
            policies = {run["environment"]["agentbox_policy"] for run, _ in pair}
            require(len(policies) == 1, "policy changed between trials")
            agentbox = [row["AgentBox"]["wall_ms"] for _, row in pair]
            boxlite = [row["BoxLite"]["wall_excluding_inspection_ms"] for _, row in pair]
            result["batches"].append(
                dict(
                    mode=mode,
                    leases=n,
                    agentbox_ms=agentbox,
                    boxlite_ms=boxlite,
                    agentbox_mean_ms=round(mean(agentbox), 3),
                    boxlite_mean_ms=round(mean(boxlite), 3),
                    wins=sum(a < b for a, b in zip(agentbox, boxlite, strict=True)),
                    time_saved_pct=round(100 * (1 - sum(agentbox) / sum(boxlite)), 2),
                )
            )
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument(
        "--suite", action="store_true", help="audit one or more matching apple_short.py suites"
    )
    selection.add_argument(
        "--archive-timings",
        action="store_true",
        help="recompute original Containerization timings without claiming isolation evidence",
    )
    parser.add_argument("runs", nargs="+", type=Path)
    args = parser.parse_args()
    summarize_one = archive_timings if args.archive_timings else summarize
    try:
        data = {str(p): json.loads(p.read_text()) for p in args.runs}
        require(len(data) == len(args.runs), "duplicate input path")
        out = (
            summarize_suite(list(data.values()))
            if args.suite
            else {k: summarize_one(v) for k, v in data.items()}
        )
    except (OSError, ValueError, KeyError, IndexError, TypeError, AttributeError) as exc:
        parser.error(f"invalid benchmark input: {exc}")
    print(json.dumps(out, indent=2))


if __name__ == "__main__":
    main()
