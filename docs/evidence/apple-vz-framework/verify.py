#!/usr/bin/env python3
"""Check the short M4 study and recompute the tables without booting a VM."""

import sys
from pathlib import Path
from statistics import mean, median

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[2] / "tools"))
import report_apple_cold as cold  # noqa: E402
from report_vz_service import mean_windows  # noqa: E402


def read(name):
    return cold.load(HERE / f"{name}.json")


def same(a, b, *keys):
    for k in keys:
        assert a[k] == b[k], k


HOST = ("host", "host_build", "arch", "host_cpus", "cpu", "host_memory")
IMAGE = ("guest", "kernel", "initrd", "runtime_layer")


def sdk(build):
    env = read("cold-ab")["environment"]
    assert env["agentbox_base_commit"] == build["agentbox"]
    vz, guard = (env["profiles"][k] for k in cold.NAMES)
    ctrl = read("kernel-ab")["environment"]["profiles"]["VZControl"]
    assert vz["apple_boot_seed"] and vz["kernel"] == build["vz_candidate"]["sha256"]
    assert ctrl["apple_boot_seed"] and ctrl["kernel"] == build["vz_control"]["sha256"]
    same(ctrl, read("../apple-vz-startup/cold-ab")["environment"], *IMAGE)
    same(
        guard,
        read("../apple-guarded/guarded/cold")["environment"],
        *IMAGE,
        "hvf_backend",
        "qemu_sha256",
        "hvf_backend_sha256",
    )
    previous = read("../apple-guarded/builds")
    assert build["guardedhvf"] == previous["guardedhvf_commit"]
    assert (
        build["guardedhvf_sha256"] == previous["guardedhvf_sha256"] == guard["hvf_backend_sha256"]
    )
    fingerprint = read("cold-ab")["warmups"][0]["VZ"]["probe"]

    for files, count, trace in (
        (["cold-ab", "cold-ba"], 12, False),
        (["kernel-ab", "kernel-ba"], 6, False),
        (["trace"], 6, True),
        (["kernel-trace"], 6, True),
        (["common-guest"], 4, True),
    ):
        runs = [read(f) for f in files]
        stats = cold.summarize(runs)
        for f, r in zip(files, runs, strict=True):
            e, p = r["environment"], r["environment"]["profiles"]
            same(
                e,
                env,
                *HOST,
                "agentbox_binary",
                "agentbox_base_commit",
                "command",
                "measurement_helper",
                "harness",
            )
            assert len(r["samples"]) == count and e["trace"] is trace
            assert e["baseline_first"] == (f.endswith("-ba") or f == "kernel-trace")
            assert r["warmups"][0]["VZ"]["probe"] == fingerprint
            if f == "common-guest":
                same(p["VZ"], guard, *IMAGE, "apple_boot_seed")
                same(p["VZ"], vz, "apple_worker")
            else:
                assert p["VZ"] == vz
            if f.startswith("kernel-"):
                assert p["VZControl"] == ctrl
            else:
                assert p["GuardedHVF"] == guard
        print(f"\n{', '.join(files)} | {stats['pairs']} pairs | trace={trace}")
        for key, values in stats["median_ms"].items():
            if not trace or key == "spawn":
                print(key, values)
        if trace:
            print("mean VZ start", stats["mean_vz_start_ms"])
            for name, parts in stats["mean_spawn_parts_ms"].items():
                print(name, "mean spawn", round(sum(parts.values()), 3), parts)
    return env, ctrl


def service(env, build, ctrl):
    data = read("markers")
    e = data["environment"]
    same(e, env, *HOST, "measurement_helper", "agentbox_binary")
    same(e, env["profiles"]["VZ"], *IMAGE, "apple_boot_seed", "dev", "agentbox_accel")
    assert e["agentbox_base_commit"] == build["service_probe"]
    assert len(data["warmups"]) == 1 and len(data["samples"]) == 5
    mean_windows(data["warmups"])
    windows = mean_windows(data["samples"])
    print("\nService windows | mean elapsed since call, interval ms")
    for k, dt in windows.items():
        print(k, round(mean(r[k] for r in data["samples"]), 4), dt)

    cpu = read("cpu")
    assert cpu["guest"] == ctrl["guest"] and cpu["os_build"] == e["host_build"]
    assert len(cpu["samples"]) == 4 and len(cpu["warmups"]) == 1
    for r in cpu["warmups"] + cpu["samples"]:
        t, c = r["events_ms"], r["service_counters"]
        for k, v in c.items():
            assert abs(t[k] - v["at_ms"]) < 0.5
    print("\nService counters | wall ms, CPU ms, million instructions")
    for a, b in (
        ("tcc_send", "tcc_reply"),
        ("sky_server", "sky_connection"),
        ("sandbox_compile", "service_xpc"),
        ("service_xpc", "callback"),
    ):
        differences = []
        for r in cpu["samples"]:
            t, c = r["events_ms"], r["service_counters"]
            differences.append(
                (
                    t[b] - t[a],
                    c[b]["cpu_ms"] - c[a]["cpu_ms"],
                    c[b]["instructions_m"] - c[a]["instructions_m"],
                )
            )
        print(a, b, *(round(mean(col), 4) for col in zip(*differences, strict=True)))


def guest(env, ctrl):
    clocks, tail = read("clocks"), read("tail")
    for d in clocks, tail:
        assert d["os_build"] == env["host_build"] and d["clock_hz"] == 24_000_000
    assert clocks["pings"] == 12 and len(clocks["warmups"]) == 1 and len(clocks["samples"]) == 5
    artifacts = clocks["artifacts"]
    probe = read("../apple-vz-startup/boot-probes")["early_rng"]
    assert artifacts["entry_marker"]["kernel"] == probe["kernel_sha256"]
    for r in clocks["warmups"] + clocks["samples"]:
        assert r.keys() == artifacts.keys()
        p = r["entry_marker"]
        assert abs(p["entry"] - p["start"] - p["entry_vs_callback"]) < 0.00002
        assert abs(p["pid1"] - p["entry"] - p["linux"]) < 0.00002
        assert p["entry"] + p["uncertainty"] < p["start"]
    entry = [r["entry_marker"] for r in clocks["samples"]]
    print(
        "\nLinux entry minus callback",
        median(p["entry_vs_callback"] for p in entry),
        "maximum half-width",
        max(p["uncertainty"] for p in entry),
    )
    print("Guest clock | median configuration, start, PID 1 minus callback")
    for k in artifacts:
        if k != "entry_marker":
            assert artifacts[k]["kernel"] == ctrl["kernel"]
        samples = [r[k] for r in clocks["samples"]]
        lag = [p["pid1"] - p["start"] for p in samples if "pid1" in p]
        print(
            k,
            median(p["configure"] for p in samples),
            median(p["start"] for p in samples),
            round(median(lag), 4) if lag else "-",
        )

    layouts = tail["artifacts"]
    same(layouts["pack"], layouts["stored"], "newc_sha256", "newc_bytes", "worker", "runtime.sqfs")
    assert layouts["pack"]["initrd"] != layouts["stored"]["initrd"]
    assert len(tail["samples"]) == 16 and len(tail["warmups"]) == 4
    print("\nFinal window | mean start, last XPC to callback, footprint MiB, PID 1 lag")
    for k, image in layouts.items():
        assert image["kernel"] == ctrl["kernel"]
        rows = [p for p in tail["samples"] if p["shape"] == k]
        assert [p["index"] for p in rows] == [1, 2, 3, 4]
        assert [p["index"] for p in tail["warmups"] if p["shape"] == k] == [0]
        for p in rows:
            t = p["event_ms"]
            assert 0 < t["compile"] < t["first_xpc"] < t["second_xpc"] < t["growth"] < t["callback"]
            assert all(abs(t[j] - v["t_ms"]) < 0.2 for j, v in p["counters"].items())
        times = [p["event_ms"] for p in rows]
        lag = [p["pid1_ms"] - p["event_ms"]["callback"] for p in rows if p.get("pid1_ms")]
        print(
            k,
            round(mean(t["callback"] for t in times), 4),
            round(mean(t["callback"] - t["second_xpc"] for t in times), 4),
            round(mean(p["counters"]["callback"]["footprint_mib"] for p in rows), 3),
            round(mean(lag), 4) if lag else "-",
        )


def pilots():
    data = read("pilots")
    print("\nExploratory only | median spawn, command, lifecycle")
    for run in (data["worker_variants"], data["layout"], *data["kernel_size"]):
        assert len(run["warmups"]) == 1
        for k in run["warmups"][0]:
            rows = [p[k] for p in run["samples"]]
            print(
                k,
                len(rows),
                *(round(median(r[t] for r in rows), 3) for t in ("spawn", "cmd", "total")),
            )
    for k, series in data["start_sequences"].items():
        assert len(series) == 2 and all(len(r) == 4 for r in series)
        print(k, series)


if __name__ == "__main__":
    if not __debug__:
        sys.exit("Run with assertions enabled")
    builds = read("builds")
    environment, control = sdk(builds)
    service(environment, builds, control)
    guest(environment, control)
    pilots()
