"""Paired Apple Silicon microVM lifecycle short test. See apple/README.md."""

import argparse
import asyncio
import inspect
import json
import os
import platform
import shutil
import subprocess
import tempfile
import time
from collections import Counter
from hashlib import sha256
from importlib.metadata import version
from pathlib import Path
from types import SimpleNamespace

import boxlite
from harness import Host, apple_options
from latency import prepare
from lifecycle import project, rows

root = Path.cwd()
base = root / ".build/boxlite-bench"

probe = """import hashlib, os, sys
from pathlib import Path
name = Path('/tmp/agentbox-bench-probe')
payload = bytes(range(256)) * 512
with name.open('xb') as stream:
    stream.write(payload)
assert name.read_bytes() == payload
print(sys.version.split()[0], hashlib.sha256(Path(sys.executable).read_bytes()).hexdigest(),
      os.getuid(), hashlib.sha256(payload).hexdigest())
"""
expected_digest = sha256(bytes(range(256)) * 512).hexdigest()


def ms(s):
    return round((time.perf_counter() - s) * 1000, 3)


def worker_stages(host, slot):
    trace = []
    path = host.db / "slots" / slot / "worker.log"
    for line in path.read_text().splitlines():
        if line.startswith(("vz_us ", "vm_us ")):
            _, stage, duration = line.split()
            trace.append([stage, int(duration)])
    return trace


def metadata(host, args, initial):
    guarded = args.accel == "hvf-guarded"
    doctor = json.loads(subprocess.check_output([host.daemon, "doctor", *host.args[2:]]))
    assert doctor["accel"] == args.accel and doctor["image"] == host.digest
    assert doctor.get("apple_boot_seed", False) is args.apple_boot_seed
    managed = guarded and args.mode in ("none", "fresh")
    assert doctor["hvf_managed"] is managed and doctor["dev"] is not managed
    assert not doctor["cgroups"]
    worker = None if guarded else sha256(args.worker.read_bytes()).hexdigest()
    assert doctor["vmm_sha256"] == (host.qemu_hash if guarded else worker)
    if guarded:
        assert doctor["hvf_backend"] == host.backend_report
        assert doctor["hvf_backend_sha256"] == host.backend_hash
        assert doctor["hvf_policy_sha256"] == host.backend_report["policy_sha256"]
    else:
        assert doctor["hvf_policy_sha256"] is None
    return dict(
        environment={
            "schema": 2,
            "host": platform.platform(),
            "host_build": subprocess.check_output(
                ["sysctl", "-n", "kern.osversion"], text=True
            ).strip(),
            "arch": platform.machine(),
            "host_cpus": os.cpu_count(),
            "cpu": subprocess.check_output(
                ["sysctl", "-n", "machdep.cpu.brand_string"], text=True
            ).strip(),
            "host_memory": int(subprocess.check_output(["sysctl", "-n", "hw.memsize"])),
            "harness": sha256(Path(__file__).read_bytes()).hexdigest(),
            "agentbox_base_commit": subprocess.check_output(
                ["git", "-C", str(root), "rev-parse", "HEAD"], text=True
            ).strip(),
            "agentbox_binary": sha256(Path(host.daemon).read_bytes()).hexdigest(),
            "guest": host.digest,
            "boxlite": version("boxlite"),
            "boxlite_source": args.boxlite_source,
            "boxlite_oci": json.loads((base / "oci/index.json").read_text())["manifests"][0][
                "digest"
            ],
            "agentbox_accel": args.accel,
            "apple_worker": worker,
            "apple_boot_seed": args.apple_boot_seed,
            "qemu_sha256": host.qemu_hash if guarded else None,
            "hvf_policy_sha256": doctor["hvf_policy_sha256"],
            "hvf_managed": managed,
            "hvf_backend_sha256": doctor["hvf_backend_sha256"],
            "hvf_backend": doctor["hvf_backend"],
            "agentbox_policy": doctor["policy"],
            "kernel": sha256((host.image_dir / "kernel").read_bytes()).hexdigest(),
            "initrd": sha256(
                (
                    host.image_dir / ("initrd.lz4" if args.apple_boot_seed else "initrd.gz")
                ).read_bytes()
            ).hexdigest(),
            "runtime_layer": (
                sha256((host.image_dir / "runtime.sqfs").read_bytes()).hexdigest()
                if args.runtime_layer
                else None
            ),
            "command": sha256(probe.encode()).hexdigest(),
            "mode": args.mode,
            "vcpus": host.profile["vcpus"],
            "guest_memory": host.profile["guest_memory"],
            "network": host.profile["network"],
            "sharing": host.profile["sharing"],
            "leases_per_turn": args.width,
            "contiguous": args.contiguous,
            "boxlite_first": args.boxlite_first,
            "initial_prepare_ms": initial,
        },
        warmups=[],
        samples=[],
    )


async def main(host, args):
    warm = args.mode != "none"
    groups = [await project(host, name, allow=warm) for name in ("alpha", "beta")]
    cycle = args.mode == "cycle"
    profile = dict(host.profile, reuse="global" if cycle else args.mode)
    if warm and not cycle:
        initial = await prepare(host, groups[0], profile)
    else:
        initial = 0
    boxlite_home = Path(tempfile.mkdtemp(prefix="bl-", dir=base))
    runtime = boxlite.Boxlite(boxlite.Options(home_dir=str(boxlite_home)))
    identities = {}
    cold_trace = args.trace_vz and args.mode == "none"
    diagnostics = [{} for _ in range(args.rounds + 1)] if cold_trace else []

    async def check_boxlite_inventory(phase):
        # The image cache survives removal. Count clone backing files separately.
        assert not await runtime.list_info(), "BoxLite inventory is not empty"
        sizes = [p.stat().st_size for p in (boxlite_home / "bases").glob("*.qcow2")]
        identities[f"boxlite_{phase}_boxes"] = 0
        identities[f"boxlite_{phase}_base_qcow2_count"] = len(sizes)
        identities[f"boxlite_{phase}_base_qcow2_bytes"] = sum(sizes)

    async def agentbox_run(i, immediately_followed):
        group = groups[i % 2]
        # A private throwaway warm-up leaves the cycle inventory empty.
        # The first measured lease includes creating and sealing its template.
        selected = dict(profile, reuse="none") if cycle and i == 0 else profile
        require_ready = warm and (not cycle or i > 1)
        start = time.perf_counter()
        vm = await group.spawn("probe", warm="required" if require_ready else "prefer", **selected)
        spawn = ms(start)
        start = time.perf_counter()
        command = await vm.run(["/usr/bin/python3", "-B", "-c", probe], timeout_s=20)
        elapsed = ms(start)
        executed = time.perf_counter()
        if cold_trace:
            # A fresh slot loses its log on removal. Inspect it outside
            # the timed phases, after the command, just like BoxLite.
            stages = worker_stages(host, rows(host, "bind")[-1]["slot"])
            assert len(dict(stages)) == len(stages), "duplicate cold stage"
            diagnostics[i]["AgentBox_us"] = dict(stages)
        start = time.perf_counter()
        await vm.stop()
        receipt = await group.wait_reclaimed(vm.batch_id)
        reclaimed = time.perf_counter()
        reclaim = round((reclaimed - start) * 1000, 3)
        reset = args.mode == "global" or (cycle and 0 < i < args.rounds)
        assert (receipt.reset_verified, receipt.destroyed) == (int(reset), int(not reset)), receipt
        if args.mode == "fresh":
            # Do not overlap a refill with the other runtime's measurements.
            start = time.perf_counter()
            async with asyncio.timeout(30):
                while host.pool_status()["states"] != {"ready": 1}:  # noqa: ASYNC110
                    await asyncio.sleep(0.005)
            identities.setdefault("refill_wait_ms", []).append(ms(start))
        if not immediately_followed:
            state = host.inspect()
            remaining = int(reset or args.mode == "fresh")
            assert state["groups_mib"] == 0 and state["slots"] == remaining, state
            assert state["reserved_mib"] == state["pool_mib"] == remaining * 768, state
        assert command.code == 0 and not command.stderr, command
        return spawn, elapsed, reclaim, command.stdout.decode().strip(), start, executed, reclaimed

    def options():
        return boxlite.BoxOptions(
            rootfs_path=str(base / "oci"),
            cpus=1,
            memory_mib=512,
            user="65534:65534",
            working_dir="/workspace",
            auto_remove=False,
            auto_resume=False,
            network=boxlite.NetworkSpec(mode="disabled"),
        )

    removed = []
    seed = None
    snapshot_box = None

    async def restore_disk(box):
        restoring = time.perf_counter()
        await box.snapshot.restore("clean")
        identities.setdefault("boxlite_restores_ms", []).append(ms(restoring))

    async def boxlite_run(i, immediately_followed):
        nonlocal seed, snapshot_box
        source = args.boxlite_source
        rollback = source == "snapshot" and i > 0
        start = time.perf_counter()
        # Provision a tenant-free disk only after the throwaway warmup.
        # Its startup, stop and final removal all count toward the batch.
        if source in {"clone", "clone-restore"} and i == 1:
            seed = await runtime.create(options())
            await seed.start()
            await seed.stop()
            identities["boxlite_seed_create_stop_ms"] = ms(start)
            if source == "clone-restore":
                saving = time.perf_counter()
                await seed.snapshot.create(name="clean")
                identities["boxlite_snapshot_ms"] = ms(saving)
        if seed is not None:
            # Stopped clone_box() forks the source disk again each time.
            # Restore the seed to a fixed parent before each subsequent fork.
            if source == "clone-restore" and i > 1:
                await restore_disk(seed)
            vm = await seed.clone_box()
        elif snapshot_box is not None:
            # stop() invalidates the execution handle. Charge reattachment to spawn.
            vm = await runtime.get(snapshot_box.id)
            assert vm is not None and vm.id == snapshot_box.id
            snapshot_box = vm
        else:
            vm = await runtime.create(options())
        try:
            await vm.start()
            if rollback and i == 1:
                # Online capture happens before the first tenant command.
                saving = time.perf_counter()
                await vm.snapshot.create(name="clean")
                identities["boxlite_snapshot_ms"] = ms(saving)
                snapshot_box = vm
            spawn = ms(start)
            start = time.perf_counter()
            command = await vm.exec_sync("/usr/bin/python3", ["-B", "-c", probe], timeout_secs=20)
            elapsed = ms(start)
            executed = time.perf_counter()
            info = await vm.info()
            assert info.cpus == 1 and info.memory_mib == 512 and info.state.running
            assert info.vmm == "libkrun"
            if cold_trace:
                metrics = await vm.metrics()
                diagnostics[i]["BoxLite_ms"] = {
                    key: getattr(metrics, key)
                    for key in (
                        "stage_box_spawn_ms",
                        "guest_boot_duration_ms",
                        "stage_container_init_ms",
                    )
                }
            identities["boxlite_vmm"] = info.vmm
            if i and args.contiguous:
                identities.setdefault("boxlite_inspect_ms", []).append(ms(executed))
        finally:
            start = time.perf_counter()
            await vm.stop()
            if rollback and i < args.rounds and snapshot_box is not None:
                await restore_disk(vm)
            else:
                await runtime.remove(vm.id)
                removed.append(vm.id)
                snapshot_box = None
            if seed is not None and i == args.rounds:
                deleting = time.perf_counter()
                await runtime.remove(seed.id)
                identities["boxlite_seed_remove_ms"] = ms(deleting)
                removed.append(seed.id)
                seed = None
            reclaimed = time.perf_counter()
            reclaim = round((reclaimed - start) * 1000, 3)
        if not immediately_followed:
            for box_id in removed:
                assert await runtime.get_info(box_id) is None
            removed.clear()
        assert command.exit_code == 0 and not command.stderr, repr(command.stderr)
        return spawn, elapsed, reclaim, command.stdout.strip(), start, executed, reclaimed

    result = metadata(host, args, initial)
    try:
        batch = args.width
        for turn in range(1 + args.rounds // batch):
            if turn == 1:
                await check_boxlite_inventory("starting")
                inventory = host.inspect()
                ready_slots = int(warm and not cycle)
                assert inventory["slots"] == ready_slots
                assert inventory["reserved_mib"] == ready_slots * 768
                assert inventory["groups_mib"] == 0
                identities["starting_slots"] = ready_slots
                identities["starting_reserved_mib"] = inventory["reserved_mib"]
                result["environment"]["load_before"] = os.getloadavg()
            order = [("AgentBox", agentbox_run), ("BoxLite", boxlite_run)]
            if (turn % 2 == 0) != args.boxlite_first:
                order.reverse()
            if turn:
                identities.setdefault("first_per_turn", []).append(order[0][0])
            first = 0 if turn == 0 else 1 + (turn - 1) * batch
            pairs = [{} for _ in range(batch if turn else 1)]
            for name, run in order:
                # No other backend, CLI or status probe runs between A's
                # release and B's workload. Both destructors are still timed.
                previous_stop = None
                begin = time.perf_counter()
                for index, pair in enumerate(pairs):
                    measurements = await run(first + index, index + 1 < len(pairs))
                    spawn, execute, reclaim, observed, stop, executed, end = measurements
                    assert observed.split()[-2:] == ["65534", expected_digest], observed
                    pair[name] = dict(
                        spawn_ms=spawn, execute_ms=execute, reclaim_ms=reclaim, probe=observed
                    )
                    if previous_stop is not None:
                        pair[name]["handoff_ms"] = round((executed - previous_stop) * 1000, 3)
                    previous_stop = stop
                if turn and args.contiguous:
                    # Include SDK gaps and final removal. Stop before inventory auditing.
                    identities.setdefault("wall_ms", {})[name] = round((end - begin) * 1000, 3)
            for index, pair in enumerate(pairs):
                assert pair["AgentBox"]["probe"] == pair["BoxLite"]["probe"], pair
                result["warmups" if turn == 0 else "samples"].append(pair)
                print(json.dumps({"pair": first + index, **pair}), flush=True)
        result["environment"]["load_after"] = os.getloadavg()
        await check_boxlite_inventory("final")
        assert not rows(host, "quarantine")
        binds = rows(host, "bind")
        assert len(binds) == args.rounds + 1
        assert groups[0].id != groups[1].id
        assert all(row["group"] == groups[i % 2].id for i, row in enumerate(binds))
        assert all(row["reserved_mib"] == 768 and row["vcpus"] == 1 for row in binds)
        identities["group_changes"] = args.rounds - 1
        identities["measured_slot_count"] = len({row["slot"] for row in binds[1:]})
        if cycle:
            assert binds[0]["slot"] != binds[1]["slot"]
            binds = binds[1:]
        if args.mode == "global" or cycle:
            assert len({row["slot"] for row in binds}) == 1
            assert [row["generation"] for row in binds] == list(range(len(binds)))
        else:
            assert len({row["slot"] for row in binds}) == len(binds)
        identities["measured_generations"] = [row["generation"] for row in binds[-args.rounds :]]
        final = host.inspect()
        host.verify_history(final, empty=args.mode in {"none", "cycle"})
        identities["final_slots"] = final["slots"]
        identities["verified_resets_including_warmup"] = final["reset_verified"]
        identities["final_reserved_mib"] = final["reserved_mib"]
        identities["cpu_unknown_intervals"] = final["settled_cpu_us"]["unknown_intervals"]
        if cold_trace:
            result["cold_stages_including_warmup"] = diagnostics
        elif args.trace_vz:
            trace = worker_stages(host, binds[0]["slot"])
            counts = Counter(stage for stage, _ in trace)
            for stage in ("FrameworkConfigure", "FrameworkStart", "FrameworkSave", "Seal"):
                assert counts[stage] == 1, (stage, counts)
            for stage in ("Load", "FrameworkStop", "FrameworkRestore", "PortAttach", "Reconnect"):
                assert counts[stage] == args.rounds + 1, (stage, counts)
            result["apple_stages_us_including_warmup"] = trace
        result["environment"].update(identities)
        (base / f"{args.label}.json").write_text(json.dumps(result, indent=2) + "\n")
    finally:
        for group in groups:
            await group.delete(force=True)
        if seed is not None:
            await runtime.remove(seed.id, force=True)
        if snapshot_box is not None:
            await runtime.remove(snapshot_box.id, force=True)
        closed = runtime.close()
        if inspect.isawaitable(closed):
            await closed
    # Only remove our own temporary cache after a successful empty inventory audit.
    shutil.rmtree(boxlite_home)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--rounds", type=int, required=True)
    parser.add_argument("--label", required=True)
    parser.add_argument("--mode", choices=("none", "fresh", "global", "cycle"), default="none")
    apple_options(parser)
    parser.add_argument("--accel", choices=("apple", "hvf-guarded"), default="apple")
    parser.add_argument("--daemon", type=Path, default=base / "target/release/agentboxd")
    parser.add_argument("--image-dir", type=Path)
    order = parser.add_mutually_exclusive_group()
    order.add_argument("--handoff", action="store_true", help="time contiguous A to B leases")
    order.add_argument(
        "--contiguous", action="store_true", help="run the complete batch per backend"
    )
    parser.add_argument("--boxlite-first", action="store_true", help="reverse the trial order")
    parser.add_argument(
        "--boxlite-source",
        choices=("create", "clone", "clone-restore", "snapshot"),
        default="create",
    )
    parser.add_argument("--trace-vz", action="store_true", help="diagnose cold or global VZ")
    args = parser.parse_args()
    if not __debug__ or not args.label.isidentifier() or args.rounds < 1:
        parser.error("use assertions, a new identifier and positive rounds")
    if args.apple_boot_seed and (args.accel != "apple" or not args.runtime_layer):
        parser.error("--apple-boot-seed requires layered native VZ")
    if args.mode == "cycle" and args.rounds < 2:
        parser.error("cycle requires at least two leases")
    if args.handoff and (args.rounds % 2 or args.mode == "fresh"):
        parser.error("handoff requires even rounds and a synchronous reclaim mode")
    if args.contiguous and args.mode not in ("none", "cycle"):
        parser.error("a complete batch must start and finish empty")
    args.width = args.rounds if args.contiguous else (2 if args.handoff else 1)
    if args.boxlite_source != "create" and args.mode != "cycle":
        parser.error("use cycle for cloning or rollback so all setup and teardown is charged")
    if args.trace_vz and (
        args.accel != "apple"
        or args.mode not in ("global", "none")
        or (args.mode == "none" and (args.contiguous or args.handoff))
    ):
        parser.error("trace global VZ or individual cold pairs")
    os.environ["AGENTBOX_TRACE_VZ"] = "1" if args.trace_vz else "0"
    os.environ["AGENTBOX_TRACE_HVF"] = "0"
    if (base / f"{args.label}.json").exists():
        parser.error("use a fresh label")
    snapshots = args.mode in ("global", "cycle")
    managed = args.accel == "hvf-guarded" and not snapshots
    config = SimpleNamespace(
        daemon=args.daemon.resolve(),
        worker=args.worker,
        runtime_layer=args.runtime_layer,
        apple_boot_seed=args.apple_boot_seed,
        arch="aarch64",
        accel=args.accel,
        dev=not managed,
        cgroup_root=None,
        image_dir=args.image_dir.resolve() if args.image_dir else None,
    )
    cap = args.rounds - 1 if args.mode == "cycle" else args.rounds + 2
    h = Host(
        config,
        slots=1,
        pool=snapshots,
        target=int(args.mode == "fresh"),
        max_resets=cap if snapshots else None,
    )
    if managed:
        h.args.append("--hvf-managed")
    with h as host:
        asyncio.run(main(host, args))
