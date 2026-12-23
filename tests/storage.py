"""Test the low watermark and offline emergency stop on an isolated 64 MiB tmpfs."""

import asyncio
import errno
import os
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

from faults import eventually
from harness import Host, options
from lifecycle import expect, isolation, project, read_exact, rows
from policies import interrupted, metrics, operator

MIB = 1 << 20
DISK = Path("/run/abx-pressure")


def verify_test_mount():
    # No command-line override. Refuse ordinary filesystems, bind mounts of
    # another directory and pre-existing contents, even on a disposable VM.
    mounts = Path("/proc/self/mountinfo").read_text().splitlines()
    entries = [row for row in mounts if row.split()[4] == str(DISK)]
    if len(entries) != 1 or " - tmpfs " not in entries[0] or entries[0].split()[3] != "/":
        raise SystemExit(f"requires a fresh test-only tmpfs mounted on {DISK}")
    if sum(row.split()[2] == entries[0].split()[2] for row in mounts) != 1:
        raise SystemExit("test filesystem is also mounted elsewhere")
    fs = os.statvfs(DISK)
    if (
        fs.f_blocks * fs.f_frsize != 64 * MIB
        or fs.f_bavail != fs.f_blocks
        or fs.f_files != 256
        or any(DISK.iterdir())
    ):
        raise SystemExit("requires an empty 64 MiB test mount with 256 inodes")
    return DISK.stat().st_dev


def reserve_to(fd, device, remaining):
    if os.fstat(fd).st_dev != device:
        raise RuntimeError("test file outside the verified mount")
    stat = os.fstatvfs(fd)
    size = stat.f_bavail * stat.f_frsize - remaining
    if not 0 < size <= 64 * MIB:
        raise RuntimeError("unexpected space on test mount")
    os.posix_fallocate(fd, os.fstat(fd).st_size, size)


@contextmanager
def reserve_inodes(directory, device, remaining):
    stat = os.statvfs(directory)
    if (
        directory.stat().st_dev != device
        or stat.f_files != 256
        or not 0 <= remaining < stat.f_favail <= stat.f_files
    ):
        raise RuntimeError("unexpected inode budget on test mount")
    created = []
    try:
        # A file unlinked before the daemon exited can release its inode
        # during allocation. Use the observed balance, with a hard bound
        # on the number of files. Never relax the exact pressure target.
        available = stat.f_favail
        while available != remaining:
            needed = available - remaining
            if needed < 0 or len(created) + available > stat.f_files:
                raise RuntimeError(
                    f"unstable test mount: {len(created)} reserved, {available} free, "
                    f"wanted {remaining} free"
                )
            for _ in range(needed):
                path = directory / f"ballast-{len(created)}"
                path.touch(exist_ok=False)
                created.append(path)
            available = os.statvfs(directory).f_favail
        yield
    finally:
        for path in created:
            path.unlink()


async def pressure(host, device):
    group = await project(host, "storage")
    old = await group.spawn_many(
        ["active", "release"], warm="required", **dict(host.profile, reuse="fresh")
    )
    await group.put("keep", b"committed", request_id="put")
    stream = await old[0].exec(["cat"])
    await stream.write(b"before")
    assert await read_exact(stream.stdout, 6) == b"before"
    limit = host.pool_status()["min_free_inodes"]
    with reserve_inodes(host.root, device, limit - 1):
        status = host.pool_status()
        assert status["storage_available_mib"] > status["min_free_mib"]
        assert status["storage_pressure"] and status["storage_available_inodes"] == limit - 1
        exported = metrics(host)
        assert exported["agentbox_host_storage_available_inodes"] == limit - 1
        assert exported["agentbox_host_storage_watermark_inodes"] == limit
        await expect("StoragePressure", group.put("keep", b"denied"))
        await expect("StoragePressure", group.spawn("blocked", **host.profile))
        assert await group.get("keep") == b"committed"
    assert not host.pool_status()["storage_pressure"]
    with tempfile.TemporaryFile(dir=host.root) as ballast:
        fd = ballast.fileno()
        reserve_to(fd, device, 8 * MIB)
        assert host.pool_status()["storage_pressure"]
        await expect("StoragePressure", group.spawn("blocked", **host.profile))
        await expect("StoragePressure", group.put("keep", b"denied"))
        await group.put("keep", b"committed", request_id="put")
        assert await group.get("keep") == b"committed"
        await old[1].stop()
        await eventually(lambda: host.pool_status()["states"] == {"leased": 1})
        assert (await group.stats())["config"]["allocated_cpu"] == 1
        await stream.write(b"live")
        assert await read_exact(stream.stdout, 4) == b"live"

        # Only this disposable daemon is stopped. Free the allocated
        # blocks before recovery even if the operator or watchdog fails.
        host.crash()
        try:
            reserve_to(fd, device, 0)
            try:
                os.posix_fallocate(fd, os.fstat(fd).st_size, 4096)
            except OSError as error:
                assert error.errno == errno.ENOSPC
            else:
                raise AssertionError("expected ENOSPC on the dedicated mount")
            with reserve_inodes(host.root, device, 0):
                try:
                    (host.root / "must-not-fit").touch(exist_ok=False)
                except OSError as error:
                    assert error.errno == errno.ENOSPC
                else:
                    raise AssertionError("expected inode exhaustion on the dedicated mount")
                operator(host, "pool-drain")
                await stream.write(b"draining")
                assert await read_exact(stream.stdout, 8) == b"draining"
                assert os.fstatvfs(fd).f_bavail == 0 and os.fstatvfs(fd).f_favail == 0
                started = time.monotonic()
                operator(host, "pool-pause")
                delay_ms = await interrupted(stream, started)
        finally:
            ballast.truncate(0)
            await asyncio.to_thread(host.start)
    receipt = await group.wait_reclaimed(old[0].batch_id)
    assert receipt.destroyed == 2 and not receipt.reset_verified
    assert await group.get("keep") == b"committed"
    await expect("StaleLease", old[0].exec(["id"]))
    inventory = host.inspect()
    assert inventory["pool_paused"] and not inventory["slots"] and not inventory["reserved_mib"]
    assert inventory["created"] == inventory["destroyed"] == 2
    assert inventory["settled_cpu_us"]["unknown_intervals"] == 0
    assert not host.pool_status()["storage_pressure"]
    operator(host, "pool-resume")
    fresh = await group.spawn("next", warm="required", **dict(host.profile, reuse="fresh"))
    assert rows(host, "bind")[-1]["slot"] not in {r["slot"] for r in rows(host, "bind")[:2]}
    await isolation([fresh], False)
    operator(host, "pool-drain")
    await fresh.stop()
    assert (await group.wait_reclaimed(fresh.batch_id)).destroyed == 1
    await group.delete()
    print(
        f"PASS  block and inode limits, offline ENOSPC drain and pause ({delay_ms} ms), recovery and fresh lease"
    )


if __name__ == "__main__":
    args = options()
    if args.dev or args.accel != "kvm" or not args.cgroup_root or not os.geteuid():
        raise SystemExit("requires non-root Linux KVM with delegated cgroup v2")
    device = verify_test_mount()
    instance = Host(args, slots=2, pool=False, target=2, temp_dir=DISK)
    instance.args.extend(["--min-free-mib", "16"])
    with instance:
        asyncio.run(pressure(instance, device))
