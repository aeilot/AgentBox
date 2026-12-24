"""Shared evidence and CPython workload for Apple Silicon VM benchmarks."""

import json
import os
import platform
import subprocess
import time
from hashlib import sha256
from pathlib import Path

from harness import ROOT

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


def profile_metadata(host, args):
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
    return {
        "agentbox_accel": args.accel,
        "apple_worker": worker,
        "apple_boot_seed": args.apple_boot_seed,
        "qemu_sha256": host.qemu_hash if guarded else None,
        "hvf_policy_sha256": doctor["hvf_policy_sha256"],
        "hvf_managed": managed,
        "dev": doctor["dev"],
        "cgroups": doctor["cgroups"],
        "hvf_backend_sha256": doctor["hvf_backend_sha256"],
        "hvf_backend": doctor["hvf_backend"],
        "agentbox_policy": doctor["policy"],
        "kernel": sha256((host.image_dir / "kernel").read_bytes()).hexdigest(),
        "initrd": sha256(
            (host.image_dir / ("initrd.lz4" if args.apple_boot_seed else "initrd.gz")).read_bytes()
        ).hexdigest(),
        "runtime_layer": (
            sha256((host.image_dir / "runtime.sqfs").read_bytes()).hexdigest()
            if args.runtime_layer
            else None
        ),
    }


def host_metadata(daemon, harness):
    return {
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
        "measurement_helper": sha256(Path(__file__).read_bytes()).hexdigest(),
        "harness": sha256(harness.read_bytes()).hexdigest(),
        "agentbox_base_commit": subprocess.check_output(
            ["git", "-C", str(ROOT), "rev-parse", "HEAD"], text=True
        ).strip(),
        "agentbox_binary": sha256(Path(daemon).read_bytes()).hexdigest(),
    }
