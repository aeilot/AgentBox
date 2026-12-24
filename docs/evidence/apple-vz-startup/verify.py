"""Recalculate the cold-start tables from this directory without starting VMs."""

import json
import math
import sys
from pathlib import Path
from statistics import median

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[2] / "tools"))
from report_apple_bench import require, summarize  # noqa: E402

COMMON = """
schema host host_build arch cpu host_cpus host_memory boxlite boxlite_oci boxlite_vmm
command harness agentbox_base_commit agentbox_binary apple_worker agentbox_accel
""".split()
PROFILE = "agentbox_policy kernel initrd runtime_layer guest apple_boot_seed".split()


def read(stem):
    return json.loads((HERE / f"{stem}.json").read_text())


def timings(rows):
    """Each total and each difference belongs to one pair before taking medians."""
    result = {}
    clocks = {
        "spawn": ("spawn_ms",),
        "execute": ("execute_ms",),
        "reclaim": ("reclaim_ms",),
        "first_result": ("spawn_ms", "execute_ms"),
        "total": ("spawn_ms", "execute_ms", "reclaim_ms"),
    }
    for name, fields in clocks.items():
        a, b = ([sum(r[side][k] for k in fields) for r in rows] for side in ("AgentBox", "BoxLite"))
        saved = [y - x for x, y in zip(a, b, strict=True)]
        result[name] = dict(
            AgentBox=round(median(a), 4),
            BoxLite=round(median(b), 4),
            wins=sum(x > 0 for x in saved),
            paired_saving=round(median(saved), 4),
            smallest_saving=round(min(saved), 4),
            reduction_pct=round(100 * (1 - median(a) / median(b)), 3),
        )
    return result


def probe_medians():
    data = read("boot-probes")
    out = {}
    for test, mode, count in (("early_rng", "seeded", 5), ("virtio_reset", "short_wait", 3)):
        probe = data[test]
        require(len(probe["pairs"]) == count, "incomplete boot probe")
        for n, row in enumerate([probe["warmup"], *probe["pairs"]]):
            require(row["first"] == ("control", mode)[n % 2], "probe order")
            for arm in ("control", mode):
                d = row[arm]
                require(all(math.isfinite(v) and v > 0 for v in d.values()), "probe duration")
                if test == "early_rng":
                    segments = (
                        "pre_freelist",
                        "freelist",
                        "to_time",
                        "rest_early",
                        "setup_to_init",
                    )
                    require(abs(sum(d[k] for k in segments) - d["linux"]) < 0.0031, "guest clock")
                else:
                    require(set(d) == {"reset1", "reset2", "reset3"}, "reset count")
                    d["sum"] = sum(d.values())
        out[test] = {
            arm: {
                k: round(median(r[arm][k] for r in probe["pairs"]), 4) for k in probe["warmup"][arm]
            }
            for arm in ("control", mode)
        }
    return out


def main():
    current = read("cold-ab")["environment"]
    original = read("control-ab")["environment"]
    historical = read("../apple-guarded/native-vz/cold")
    summarize(historical)
    require(original["guest"] == historical["environment"]["guest"], "baseline image changed")
    require(current["guest"] != original["guest"], "missing new guest")
    require(current["agentbox_accel"] == "apple" and current["boxlite"] == "0.17.4", "backend")
    reference = historical["warmups"][0]["AgentBox"]["probe"]
    output = {"historical": timings(historical["samples"])}
    seen = set()

    def trial(stem, seeded, n, reverse=False, batch=False, trace=False):
        run = read(stem)
        report = summarize(run)
        env = run["environment"]
        profile = current if seeded else original
        require(all(env[k] == current[k] for k in COMMON), "different host, runner or workload")
        require(all(env[k] == profile[k] for k in PROFILE), "different image or policy")
        require(env["apple_boot_seed"] is seeded and env["boxlite_first"] is reverse, "arm")
        require(env["mode"] == "none" and env["boxlite_source"] == "create", "unexpected reuse")
        require(env["boxlite_starting_boxes"] == env["boxlite_final_boxes"] == 0, "inventory")
        require(
            env["contiguous"] is batch and env["leases_per_turn"] == (n if batch else 1), "turn"
        )
        require(("mean_cold_stages_ms" in report) is trace and report["rounds"] == n, "trial")
        require(run["warmups"][0]["AgentBox"]["probe"] == reference, "workload changed")
        fingerprint = json.dumps(run["samples"], sort_keys=True)
        require(fingerprint not in seen, "duplicate samples")
        seen.add(fingerprint)
        return run["samples"], report

    for name, seeded, n in [("control", False, 6), ("cold", True, 12)]:
        rows = []
        for order in ["ab", "ba"]:
            samples, _ = trial(f"{name}-{order}", seeded, n, reverse=order == "ba")
            rows.extend(samples)
        output[name] = timings(rows)
    for name in ("control", "seeded"):
        _, trace = trial(f"trace-{name}", name == "seeded", 6, trace=True)
        output[f"trace-{name}"] = trace["mean_cold_stages_ms"]
    for order in ("ab", "ba"):
        _, batch = trial(f"four-{order}", True, 4, reverse=order == "ba", batch=True)
        output[f"four-{order}"] = {
            "AgentBox": batch["AgentBox"]["wall_ms"],
            "BoxLite": batch["BoxLite"]["wall_excluding_inspection_ms"],
        }
    output["probes"] = probe_medians()
    print(json.dumps(output, indent=2))


if __name__ == "__main__":
    main()
