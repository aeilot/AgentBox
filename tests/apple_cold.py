"""Pair direct VZ with managed GuardedHVF, or with one changed VZ part, on one Mac."""

import argparse
import asyncio
import json
import os
import platform
import sys
import time
from contextlib import ExitStack
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace

from apple_measure import host_metadata, probe, profile_metadata, worker_stages
from harness import ROOT, Host
from lifecycle import project, rows

sys.path.insert(0, str(ROOT / "tools"))
from build_vz_worker import describe  # noqa: E402
from report_apple_cold import check_control, check_workers, summarize  # noqa: E402


def sides(args):
    """The comparison kind, then the daemon, image and worker of VZ and its baseline."""
    daemon, image, worker = ours = (args.daemon, args.vz_image, args.worker)
    if args.hvf_image:
        kind, name, other = "guardedhvf", "GuardedHVF", (daemon, args.hvf_image, None)
    elif args.control_worker:
        kind, name, other = "worker", "VZWorkerControl", (daemon, image, args.control_worker)
    elif args.control_daemon:
        kind, name, other = "daemon", "VZDaemonControl", (args.control_daemon, image, worker)
    elif args.control_guest:
        kind, name, other = "guest", "VZGuestControl", (daemon, args.control_guest, worker)
    elif args.containerization_worker:
        kind, name = "containerization", "Containerization"
        other = (daemon, args.containerization_image or image, args.containerization_worker)
    else:
        kind, name, other = "kernel", "VZControl", (daemon, args.control_image, worker)
    return kind, {"VZ": ours, name: other}


def configure(args, stack):
    comparison, pair = sides(args)
    builds = {}
    if comparison == "worker":
        # Refuse an unknown or repeated worker before any service or clock.
        builds = {name: describe(worker) for name, (*_, worker) in pair.items()}
        check_workers(*builds.values())
    hosts, configs = {}, {}
    for name, (daemon, image, worker) in pair.items():
        native = name != "GuardedHVF"
        config = SimpleNamespace(
            daemon=daemon,
            arch="aarch64",
            mode="none",
            dev=native,
            cgroup_root=None,
            runtime_layer=True,
            worker=worker,
            accel="apple" if native else "hvf-guarded",
            apple_boot_seed=native and name != "Containerization" and args.apple_boot_seed,
            image_dir=image.resolve(strict=True),
        )
        host = Host(config, slots=1, pool=False)
        if not native:
            host.args.append("--hvf-managed")
        hosts[name] = stack.enter_context(host)
        configs[name] = config

    def identify():
        """Ask each daemon and reread each artifact. Also used after the clocks."""
        profiles = {
            name: dict(guest=host.digest, **profile_metadata(host, configs[name]))
            for name, host in hosts.items()
        }
        for name in builds:
            profiles[name]["worker_build"] = describe(configs[name].worker)
        if comparison == "daemon":
            for name, config in configs.items():
                binary = sha256(config.daemon.read_bytes()).hexdigest()
                profiles[name]["agentbox_binary"] = binary
        check_control(profiles, comparison)
        return dict(
            host_metadata(args.daemon, Path(__file__)), comparison=comparison, profiles=profiles
        )

    return hosts, identify


def empty(host):
    state = host.inspect()
    assert state["slots"] == state["reserved_mib"] == 0
    assert state["pool_mib"] == state["groups_mib"] == 0
    assert state["reset_verified"] == 0
    return state


async def sample(host, group, trace):
    profile = dict(host.profile, reuse="none")
    begin = time.perf_counter_ns()
    vm = await group.spawn("probe", warm="prefer", **profile)
    spawned = time.perf_counter_ns()
    command = await vm.run(["/usr/bin/python3", "-B", "-c", probe], timeout_s=20)
    executed = time.perf_counter_ns()
    record = {}
    if trace:
        # Destruction removes the log. Collect between clocks, never during spawn.
        stages = worker_stages(host, rows(host, "bind")[-1]["slot"])
        assert len(dict(stages)) == len(stages), "duplicate stage"
        record["stages_us"] = dict(stages)
    stop = time.perf_counter_ns()
    await vm.stop()
    receipt = await group.wait_reclaimed(vm.batch_id)
    reclaimed = time.perf_counter_ns()
    assert command.code == 0 and not command.stderr
    assert receipt.destroyed == 1 and receipt.reset_verified == 0
    empty(host)
    record.update(
        spawn_ms=(spawned - begin) / 1e6,
        execute_ms=(executed - spawned) / 1e6,
        reclaim_ms=(reclaimed - stop) / 1e6,
        probe=command.stdout.decode().strip(),
    )
    return record


def audit(host, groups, count, destroyed):
    bindings = rows(host, "bind")
    assert len(bindings) == count and not rows(host, "quarantine")
    assert groups[0].id != groups[1].id
    for i, row in enumerate(bindings):
        assert row["group"] == groups[i % 2].id
        assert row["reserved_mib"] == 768 and row["vcpus"] == 1
    final = empty(host)
    report = host.verify_history(final, empty=True)
    return dict(
        distinct_slots=len({row["slot"] for row in bindings}),
        generations=[row["generation"] for row in bindings],
        group_changes=sum(
            a["group"] != b["group"] for a, b in zip(bindings[:-1], bindings[1:], strict=True)
        ),
        reservations=report["reservations"],
        resets=report["verified_resets"],
        destroyed=destroyed,
        final_slots=report["active_reservations"],
        final_reserved_mib=final["reserved_mib"],
        cpu_unknown_intervals=report["unknown_intervals"],
    )


async def trial(args, hosts, identify):
    identity = identify()
    env = dict(
        **identity,
        command=sha256(probe.encode()).hexdigest(),
        baseline_first=args.baseline_first,
        trace=args.trace,
        mode="none",
        reservation_mib=768,
    )
    groups = {}
    for name, host in hosts.items():
        groups[name] = [await project(host, g, allow=False) for g in ("alpha", "beta")]
        profile = dict(host.profile, reuse="none")
        assert profile.pop("image") == env["profiles"][name]["guest"]
        assert env.setdefault("resources", profile) == profile
    names = tuple(hosts)
    destroyed = dict.fromkeys(names, 0)
    result = dict(schema=1, environment=env, warmups=[], samples=[], audit={})
    for i in range(args.rounds + 1):
        if i == 1:
            env["load_before"] = os.getloadavg()
        order = names if (i % 2 == 1) != args.baseline_first else names[::-1]
        pair = {"first": order[0]}
        for name in order:
            empty(hosts[name])
            pair[name] = await sample(hosts[name], groups[name][i % 2], args.trace)
            destroyed[name] += 1  # sample() has checked this lease's receipt
        assert pair["VZ"]["probe"] == pair[names[1]]["probe"]
        result["samples" if i else "warmups"].append(pair)
    env["load_after"] = os.getloadavg()
    for name, host in hosts.items():
        result["audit"][name] = audit(host, groups[name], args.rounds + 1, destroyed[name])
        for group in groups[name]:
            await group.delete()
    assert identify() == identity, "an artifact changed during the run"
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--daemon", type=Path, default=ROOT / "target/release/agentboxd")
    parser.add_argument("--worker", required=True, type=Path)
    parser.add_argument("--vz-image", required=True, type=Path)
    other = parser.add_mutually_exclusive_group(required=True)
    other.add_argument("--hvf-image", type=Path)
    other.add_argument(
        "--control-image", type=Path, help="same VZ worker and user space, different kernel"
    )
    other.add_argument(
        "--control-worker",
        type=Path,
        help="same VZ image, different worker, both from tools/build_vz_worker.py",
    )
    other.add_argument(
        "--control-daemon", type=Path, help="same VZ image and worker, different agentboxd"
    )
    other.add_argument(
        "--control-guest", type=Path, help="same VZ kernel and worker, different user space"
    )
    other.add_argument(
        "--containerization-worker",
        type=Path,
        help="Apple's Containerization worker. It never uses a boot seed",
    )
    parser.add_argument(
        "--containerization-image", type=Path, help="its guest, by default the VZ image"
    )
    parser.add_argument("--apple-boot-seed", action="store_true")
    parser.add_argument("--baseline-first", action="store_true")
    parser.add_argument("--trace", action="store_true", help="separate diagnostic runs only")
    parser.add_argument("--rounds", type=int, default=6, choices=range(2, 13, 2))
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if not __debug__ or platform.system() != "Darwin" or platform.machine() != "arm64":
        parser.error("run on Apple Silicon with Python assertions enabled")
    if args.containerization_image and not args.containerization_worker:
        parser.error("--containerization-image needs --containerization-worker")
    if args.output.exists():
        parser.error("refusing to overwrite an existing run")
    os.environ["AGENTBOX_TRACE_HVF"] = os.environ["AGENTBOX_TRACE_VZ"] = str(int(args.trace))
    with ExitStack() as stack:
        result = asyncio.run(trial(args, *configure(args, stack)))
    summary = summarize([result])
    with args.output.open("x") as output:
        print(json.dumps(result, indent=2), file=output)
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
