"""Opt-in Apple service diagnostics with no tenant command or production logging hook."""

import argparse
import asyncio
import json
import os
import platform
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from apple_measure import host_metadata, profile_metadata
from harness import ROOT, Host
from lifecycle import project, rows
from vz_boot_seed import APPLE, compile_worker

sys.path.insert(0, str(ROOT / "tools"))
from report_vz_service import SERVICE, align, mean_windows  # noqa: E402


def instrument(directory):
    source = (APPLE / "Sources/AgentBoxApple/Worker.swift").read_text()
    anchor = """instance.vzVirtualMachine.start { result in
                    let callback = StageTimer()"""
    assert source.count(anchor) == 1, "update the VZ clock boundaries"
    stamped = r"""let call = mach_continuous_time()
                instance.vzVirtualMachine.start { result in
                    let stop = mach_continuous_time()
                    let callback = StageTimer()
                    var scale = mach_timebase_info_data_t()
                    mach_timebase_info(&scale)
                    let line = "service_ticks \(call) \(stop) \(scale.numer) \(scale.denom)\n"
                    FileHandle.standardError.write(Data(line.utf8))"""
    worker = directory / "Worker.swift"
    worker.write_text(source.replace(anchor, stamped))
    return compile_worker(directory, "vz-service-clock", worker, APPLE / "Native/Native.swift")


def services():
    # This user's executable names only. Do not inspect command-line arguments.
    text = subprocess.check_output(
        ["/bin/ps", "-ww", "-U", str(os.getuid()), "-o", "pid=,comm="], text=True, timeout=5
    )
    result = set()
    for line in text.splitlines():
        fields = line.split(None, 1)
        if len(fields) == 2 and Path(fields[1]).name == SERVICE:
            result.add(int(fields[0]))
    return result


def events_by_pid(clocks, seconds):
    # Filter before reading messages. Reject ambiguous concurrent launches.
    data = {pid: [] for pid in clocks}
    pids = ",".join(str(pid) for pid in clocks)
    predicate = f'process == "{SERVICE}" AND processID IN {{{pids}}}'
    lines = subprocess.check_output(
        [
            "/usr/bin/log",
            "show",
            "--last",
            f"{seconds}s",
            "--style",
            "ndjson",
            "--info",
            "--debug",
            "--predicate",
            predicate,
        ],
        text=True,
        timeout=30,
    )
    for line in lines.splitlines():
        if not line.startswith("{"):
            continue
        event = json.loads(line)
        if (pid := event.get("processID")) in clocks:
            data[pid].append(event)
    return [align(data[pid], bounds) for pid, bounds in clocks.items()]


def clock(host):
    slot = rows(host, "bind")[-1]
    path = host.db / "slots" / slot["slot"] / "worker.log"
    (line,) = [s for s in path.read_text().splitlines() if s.startswith("service_ticks ")]
    return tuple(map(int, line.split()[1:]))


async def collect(host, rounds):
    group = await project(host, "diagnostic", allow=False)
    profile = dict(host.profile, reuse="none")
    clocks = {}
    for _ in range(rounds + 1):
        before = services()
        vm = await group.spawn("probe", warm="prefer", **profile)
        try:
            new = services() - before
            if len(new) != 1:
                raise RuntimeError("expected exactly one new VZ service for this user")
            pid = new.pop()
            assert pid not in clocks
            clocks[pid] = clock(host)
        finally:
            await vm.stop()
            receipt = await group.wait_reclaimed(vm.batch_id)
            assert receipt.destroyed == 1 and receipt.reset_verified == 0
        state = host.inspect()
        assert state["slots"] == state["reserved_mib"] == 0
    assert not rows(host, "quarantine")
    await group.delete()
    host.verify_history(host.inspect(), empty=True)
    return clocks


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--daemon", type=Path, default=ROOT / "target/release/agentboxd")
    parser.add_argument("--image-dir", type=Path, required=True)
    parser.add_argument("--rounds", type=int, default=4, choices=range(2, 7))
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if not __debug__ or platform.system() != "Darwin" or platform.machine() != "arm64":
        parser.error("run on Apple Silicon with assertions enabled")
    if args.output.exists():
        parser.error("refusing to overwrite an existing run")
    args.image_dir = args.image_dir.resolve(strict=True)
    args.accel, args.arch, args.mode = "apple", "aarch64", "none"
    args.dev = args.runtime_layer = args.apple_boot_seed = True
    args.cgroup_root = None
    os.environ["AGENTBOX_TRACE_VZ"] = "1"
    with tempfile.TemporaryDirectory(prefix="abx-vz-service-") as lab:
        args.worker = instrument(Path(lab))
        with Host(args, slots=1, pool=False) as host:
            env = dict(
                **host_metadata(host.daemon, Path(__file__)),
                guest=host.digest,
                **profile_metadata(host, args),
            )
            start = time.monotonic()
            clocks = asyncio.run(collect(host, args.rounds))
    # The unified log may lag the callback. Only successful, complete joins
    # are usable. Never serialize the process IDs, absolute ticks or messages.
    time.sleep(0.5)
    samples = events_by_pid(clocks, int(time.monotonic() - start) + 3)
    report = dict(environment=env, warmups=samples[:1], samples=samples[1:])
    summary = mean_windows(report["samples"])
    with args.output.open("x") as f:
        print(json.dumps(report, indent=2), file=f)
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
