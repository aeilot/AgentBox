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

from apple_measure import host_metadata, profile_metadata, worker_stages
from harness import ROOT, Host
from lifecycle import project, rows

sys.path.insert(0, str(ROOT / "tools"))
from build_vz_worker import NAME, SOURCES, build  # noqa: E402
from report_vz_service import SERVICE, STAGES, group_events, join, summarize  # noqa: E402

WORKER = SOURCES[0]


CLOCK = "service_ticks "


def instrument(directory):
    """Stamp one start on the unified log's clock. Print after the last boundary."""
    source = (ROOT / WORKER).read_text()

    def edit(before, after):
        nonlocal source
        assert source.count(before) == 1, "update the VZ clock boundaries"
        source = source.replace(before, after)

    edit(
        "@main\nstruct Worker {",
        """// Written only on the VZ queue, then read after the continuation resumes.
final class LaunchClock: @unchecked Sendable {
    var ticks = [UInt64](repeating: 0, count: 5)
}

@main
struct Worker {""",
    )
    edit(
        """        let bounds: Boundaries = try await""",
        """        let clock = LaunchClock()
        let requested = mach_continuous_time()
        let bounds: Boundaries = try await""",
    )
    edit(
        """                instance.vzVirtualMachine.start { result in
                    let callback = StageTimer()""",
        """                clock.ticks[1] = mach_continuous_time()
                instance.vzVirtualMachine.start { result in
                    clock.ticks[3] = mach_continuous_time()
                    let callback = StageTimer()""",
    )
    edit(
        """                entered.finish("FrameworkSubmit")""",
        """                clock.ticks[2] = mach_continuous_time()
                entered.finish("FrameworkSubmit")""",
    )
    edit(
        """        let resumed = StageTimer()
""",
        """        let resumed = StageTimer()
        clock.ticks[4] = mach_continuous_time()
        clock.ticks[0] = requested
        var scale = mach_timebase_info_data_t()
        mach_timebase_info(&scale)
        let stamps = clock.ticks.map(String.init) + [String(scale.numer), String(scale.denom)]
        FileHandle.standardError.write(
            Data(("service_ticks " + stamps.joined(separator: " ") + "\\n").utf8))
""",
    )
    for name in SOURCES:
        path = directory / "source" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes((ROOT / name).read_bytes())
    (directory / "source" / WORKER).write_text(source)
    return build(directory / "source", directory / "worker")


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


def events_by_pid(pids, seconds):
    # Filter before reading messages. Reject ambiguous concurrent launches.
    chosen = ",".join(str(pid) for pid in pids)
    text = subprocess.check_output(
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
            f'process == "{SERVICE}" AND processID IN {{{chosen}}}',
        ],
        text=True,
        timeout=30,
    )
    return group_events(text, pids)


def clock(host):
    slot = rows(host, "bind")[-1]["slot"]
    path = host.db / "slots" / slot / "worker.log"
    (line,) = [s for s in path.read_text().splitlines() if s.startswith(CLOCK)]
    recorded = [(k, us) for k, us in worker_stages(host, slot) if k in STAGES]
    assert len(recorded) == len(STAGES), "missing or duplicate stage"
    return tuple(map(int, line.split()[1:])), dict(recorded)


async def gone(pid):
    """The service must leave with its VM. Otherwise it belonged to another launch."""
    for _ in range(200):
        if pid not in services():
            return
        await asyncio.sleep(0.01)
    raise RuntimeError("the new VZ service outlived this VM")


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
        await gone(pid)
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
        record = instrument(Path(lab))
        args.worker = Path(lab) / "worker" / NAME
        with Host(args, slots=1, pool=False) as host:
            env = dict(
                **host_metadata(host.daemon, Path(__file__)),
                guest=host.digest,
                worker_build=record,
                **profile_metadata(host, args),
            )
            start = time.monotonic()
            clocks = asyncio.run(collect(host, args.rounds))
    # The unified log may lag the callback. Only successful, complete joins
    # are usable. Never serialize the process IDs, absolute ticks or messages.
    time.sleep(0.5)
    events = events_by_pid(clocks, int(time.monotonic() - start) + 3)
    samples = [join(events[pid], *measured) for pid, measured in clocks.items()]
    report = dict(schema=2, environment=env, warmups=samples[:1], samples=samples[1:])
    summary = summarize(report["samples"])
    with args.output.open("x") as f:
        print(json.dumps(report, indent=2), file=f)
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
