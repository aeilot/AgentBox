"""Exercise one-slot recycling, isolation and retirement on Apple Silicon or KVM."""

import argparse
import asyncio
import platform
import shutil
import stat
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

from faults import damage_test_baseline, eventually
from harness import Host, apple_options
from latency import PROBE, prepare
from lifecycle import project, rows

root = Path.cwd()
CHECKS = """
import os
from pathlib import Path
assert os.getuid() == os.getgid() == 65534
status = dict(line.split(":", 1) for line in Path("/proc/self/status").read_text().splitlines())
assert int(status["NoNewPrivs"]) == 1 and int(status["CapEff"], 16) == 0
assert set(os.listdir("/sys/class/net")) == {"lo"}
assert not any(os.access("/dev/vport0p1", flag) for flag in (os.R_OK, os.W_OK))
"""

LAYER_CHECKS = """
import sqlite3
assert Path("/sys/block/vda/ro").read_text().strip() == "1"
assert not any(os.access("/dev/vda", flag) for flag in (os.R_OK, os.W_OK))
mounts = [line.split() for line in Path("/proc/mounts").read_text().splitlines()]
layer, = [fields for fields in mounts if fields[1] == "/runtime"]
assert layer[2] == "squashfs" and {"ro", "nodev", "nosuid"} <= set(layer[3].split(","))
assert Path(sqlite3.__file__).resolve().is_relative_to("/runtime")
assert sqlite3.connect(":memory:").execute("select 42").fetchone() == (42,)
"""


def change_one_byte(path):
    with path.open("r+b") as image:
        image.seek(-1, 2)
        changed = image.read(1)[0] ^ 1
        image.seek(-1, 2)
        image.write(bytes([changed]))


async def run(host, mode, runtime_layer):
    groups = [await project(host, name) for name in ("a", "b")]
    profile = dict(host.profile, reuse=mode)
    seen = set()
    for i in range(4):
        group = groups[i % 2]
        ready = await prepare(host, group, profile)
        start = time.monotonic()
        agent = await group.spawn("agent", warm="required", **profile)
        claim = time.monotonic()
        extra = LAYER_CHECKS if runtime_layer else 'assert not Path("/runtime").exists()\n'
        result = await agent.run(["python3", "-c", CHECKS + extra + PROBE])
        end = time.monotonic()
        assert result.code == 0 and result.stdout not in seen, result
        seen.add(result.stdout)
        # Exercise the data port before and after restore. Use distinct
        # payloads per lease, including a partial final transport frame.
        payload = bytes(range(256)) * 512 + bytes([i])
        echo = await agent.run(["cat"], stdin=payload, timeout_s=10)
        assert (echo.code, echo.stderr) == (0, b"") and echo.stdout == payload
        stopping = time.monotonic()
        await agent.stop()
        receipt = await group.wait_reclaimed(agent.batch_id)
        print(
            ready,
            1000 * (claim - start),
            1000 * (end - claim),
            1000 * (time.monotonic() - stopping),
            receipt,
            flush=True,
        )
        assert receipt.reset_verified == int(mode == "global" and i % 2 == 0)
        assert receipt.destroyed == 1 - receipt.reset_verified
    binds = rows(host, "bind")
    slots = [row["slot"] for row in binds]
    assert [row["generation"] for row in binds] == ([0, 1, 0, 1] if mode == "global" else [0] * 4)
    if mode == "global":
        assert slots[0] == slots[1] and slots[2] == slots[3] and slots[0] != slots[2]
    else:
        assert len(set(slots)) == 4
    if mode == "global":
        # One fault per daemon. A failed reset blocks further snapshot
        # admissions, including any attempt to prepare a second fault.
        await prepare(host, groups[0], profile)
        agent = await groups[0].spawn("fault", warm="required", **profile)
        sid = rows(host, "bind")[-1]["slot"]
        assert not (host.db / "slots" / sid / "vmm/machine.vzstate").exists()
        if runtime_layer:
            layer = host.db / "slots" / sid / "runtime.sqfs"
            assert not layer.samefile(host.image_dir / "runtime.sqfs")
            assert stat.S_IMODE(layer.stat().st_mode) == 0o400
            layer.chmod(0o600)
            change_one_byte(layer)
            layer.chmod(0o400)
        else:
            damage_test_baseline(host, sid)
        await agent.stop()
        receipt = await groups[0].wait_reclaimed(agent.batch_id)
        assert receipt.destroyed == 1 and receipt.reset_verified == 0
        (failure,) = [q for q in rows(host, "quarantine") if q["slot"] == sid]
        assert failure["reason"] == "reset_failed" and failure["shim"]["failed"] == "digest"
        assert host.pool_status()["reset_blocked"]
    for g in groups:
        await g.delete()
    host.proc.terminate()
    assert await asyncio.to_thread(host.proc.wait, 30) == 0
    final = host.inspect()
    assert final["slots"] == final["reserved_mib"] == 0
    host.verify_history(final, empty=True)


async def reject_changed_boot(host, image):
    group = await project(host, "tamper")
    # Change one byte after daemon admission without altering the file length.
    change_one_byte(image)
    await group.prewarm(count=1, **host.profile)
    await eventually(lambda: bool(rows(host, "quarantine")), limit=15)
    assert rows(host, "quarantine")[0]["reason"] == "boot_failed"
    assert not rows(host, "prepared") and not rows(host, "bind")
    await eventually(lambda: host.inspect()["slots"] == 0, limit=15)
    assert host.inspect()["reserved_mib"] == 0
    await group.delete()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("accel", choices=("apple", "hvf", "hvf-guarded", "kvm"))
    parser.add_argument("mode", choices=("fresh", "global", "tamper"))
    parser.add_argument("--image-dir", type=Path)
    apple_options(parser)
    parser.add_argument("--cgroup-root", type=Path)
    parser.add_argument(
        "--daemon", type=Path, default=root / ".build/boxlite-bench/target/release/agentboxd"
    )
    args = parser.parse_args()
    if args.runtime_layer and args.accel not in ("apple", "hvf-guarded"):
        parser.error("the optional runtime layer requires an Apple Silicon profile")
    if not __debug__ or (args.accel not in ("apple", "hvf-guarded") and args.mode != "global"):
        parser.error("enable assertions and choose an Apple guest or hvf/kvm global")
    if (args.accel == "kvm") != bool(args.cgroup_root):
        parser.error("KVM requires an isolated, delegated cgroup root")
    arch = platform.machine() if args.accel == "kvm" else "aarch64"
    default_image = (
        root
        / ".build"
        / {"apple": "apple-guest", "hvf-guarded": "apple-diskless"}.get(args.accel, arch)
    )
    config = SimpleNamespace(
        daemon=args.daemon.resolve(),
        worker=args.worker,
        runtime_layer=args.runtime_layer,
        arch=arch,
        accel=args.accel,
        dev=args.accel != "kvm",
        cgroup_root=args.cgroup_root,
        image_dir=(args.image_dir or default_image).resolve(),
    )
    with tempfile.TemporaryDirectory(prefix="abx-image-") as tmp:
        if args.mode == "tamper":
            artifacts = ["digest", "kernel", "initrd.gz"]
            if args.runtime_layer:
                artifacts.append("runtime.sqfs")
            for artifact in artifacts:
                shutil.copyfile(config.image_dir / artifact, Path(tmp) / artifact)
            config.image_dir = Path(tmp)
        snapshot = args.mode != "fresh"
        host = Host(config, slots=1, pool=snapshot, target=int(not snapshot), max_resets=1)
        if snapshot and config.accel != "apple":
            host.args += ["--template-pool"]
        with host:
            if args.mode == "tamper":
                artifact = "runtime.sqfs" if args.runtime_layer else "initrd.gz"
                asyncio.run(reject_changed_boot(host, Path(tmp) / artifact))
            else:
                asyncio.run(run(host, args.mode, args.runtime_layer))


if __name__ == "__main__":
    main()
