"""Short Apple Silicon acceptance tests for exclusive, single-use GuardedHVF hosts."""

import argparse
import asyncio
import json
import shutil
import subprocess
from pathlib import Path

from faults import eventually
from harness import Host
from lifecycle import expect, project, rows
from template_pool import change_one_byte, run


def service(args, *, warm):
    host = Host(args, slots=1, pool=False, target=int(warm))
    host.args.append("--hvf-managed")
    return host


def doctor(host):
    command = [host.daemon, "doctor", *host.args[2:]]
    checked = json.loads(subprocess.check_output(command, timeout=15))
    assert checked["hvf_managed"] and not checked["dev"] and not checked["cgroups"]
    assert checked["hvf_backend"] == host.backend_report
    assert checked["pool_strategy"] == "replace" and checked["max_snapshot_resets"] == 0
    rejected = [
        [*command, "--dev"],
        [*command, "--allow-snapshot-reuse"],
        [*command, "--template-pool"],
        [*command, "--qemu-img", host.qemu],
        [*command, "--apple-worker", host.backend],
        [*command, "--min-available-memory-mib", "1"],
    ]
    for option in (
        "--image-digest",
        "--hvf-policy-sha256",
        "--hvf-qemu-sha256",
        "--hvf-runtime-sha256",
        "--hvf-backend-sha256",
    ):
        pos = command.index(option)
        rejected.append(command[:pos] + command[pos + 2 :])
        altered = command.copy()
        altered[pos + 1] = ("sha256:" if option == "--image-digest" else "") + "0" * 64
        rejected.append(altered)
    for accel in ("hvf", "apple", "tcg"):
        altered = command.copy()
        altered[command.index("--accel") + 1] = accel
        rejected.append(altered)
    for invalid in rejected:
        result = subprocess.run(invalid, timeout=15, capture_output=True)
        assert result.returncode in (1, 2) and not result.stdout and result.stderr, result
    print(f"doctor rejected {len(rejected)} invalid configurations")


async def exclusive(host, layered):
    group = await project(host, "strict")
    info = await host.client("strict").info()
    assert info["hvf_managed"] and not info["dev"] and not info["enforced"]
    assert info["pool_strategy"] == "replace" and info["shared_members"] == 0
    assert not info["capabilities"]["shared"]
    await expect("IsolationUnavailable", group.spawn("bad", isolation="shared"))
    await expect("IsolationUnavailable", group.spawn("online", image=host.digest, network="open"))
    await group.delete()
    await run(host, "fresh", layered)
    print("exclusive replacements passed, ledger empty")


async def fail_closed(host, copy):
    group = await project(host, "changed")
    change_one_byte(copy)
    await expect("PoolTimeout", group.spawn("untrusted", image=host.digest, timeout_s=2))
    await eventually(lambda: bool(rows(host, "quarantine")), limit=5)
    assert rows(host, "quarantine")[0]["reason"] == "boot_failed"
    assert not rows(host, "prepared") and not rows(host, "bind")
    await eventually(lambda: host.inspect()["slots"] == 0, limit=5)
    assert host.inspect()["reserved_mib"] == 0
    await group.delete()
    print("modified backend quarantined before first lease")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--image-dir", required=True, type=Path)
    parser.add_argument("--runtime-layer", action="store_true")
    parser.add_argument(
        "--daemon", type=Path, default=Path(".build/boxlite-bench/target/release/agentboxd")
    )
    args = parser.parse_args()
    if not __debug__:
        parser.error("enable assertions")
    args.image_dir = args.image_dir.resolve()
    args.daemon = args.daemon.resolve()
    args.arch, args.accel, args.dev, args.cgroup_root = "aarch64", "hvf-guarded", False, None
    host = service(args, warm=True)
    doctor(host)
    with host:
        asyncio.run(exclusive(host, args.runtime_layer))
    host = service(args, warm=False)
    copy = Path(shutil.copy(host.backend, host.root / "guarded-hvf"))
    copy.chmod(0o700)
    host.args[host.args.index("--hvf-backend") + 1] = copy
    with host:
        asyncio.run(fail_closed(host, copy))


if __name__ == "__main__":
    main()
