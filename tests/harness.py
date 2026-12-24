"""Dedicated temporary service for real-VM integration tests. No production state is used."""

import argparse
import json
import os
import platform
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
from hashlib import sha256
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SDK = ROOT / "sdk/python"
sys.path.insert(0, str(SDK))
from agentbox import AgentBoxError, Client, Group, Workspace  # noqa: E402

__all__ = [
    "AgentBoxError",
    "Client",
    "Group",
    "Host",
    "ROOT",
    "Workspace",
    "apple_options",
    "options",
]


def apple_options(parser):
    parser.add_argument("--worker", type=Path, default=ROOT / ".build/boxlite-bench/test-apple")
    parser.add_argument("--runtime-layer", action="store_true", help="pinned read-only SquashFS")
    parser.add_argument("--apple-boot-seed", action="store_true", help="native VZ boot seed v1")


def options(extend=None):
    if not __debug__:
        raise SystemExit("assertions must be enabled for live acceptance tests")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--arch", default={"arm64": "aarch64"}.get(platform.machine(), platform.machine())
    )
    parser.add_argument("--daemon", type=Path, default=ROOT / "target/debug/agentboxd")
    parser.add_argument(
        "--accel", choices=["kvm", "hvf", "hvf-guarded", "tcg", "apple"], default="kvm"
    )
    apple_options(parser)
    parser.add_argument("--dev", action="store_true")
    parser.add_argument("--cgroup-root", type=Path)
    parser.add_argument("--image-dir", type=Path)
    parser.add_argument("--pipeline", type=Path, default=ROOT / "examples/ai_pipeline.py")
    parser.add_argument("--rounds", type=int, default=20, help="only for soak.py")
    if extend:
        extend(parser)
    args = parser.parse_args()
    if args.accel in ("apple", "hvf-guarded") and (
        not args.dev or args.arch != "aarch64" or args.cgroup_root
    ):
        parser.error("Apple Silicon profiles require --dev on arm64 without a cgroup root")
    if args.runtime_layer and args.accel not in ("apple", "hvf-guarded"):
        parser.error("--runtime-layer requires an Apple Silicon profile")
    if args.apple_boot_seed and (args.accel != "apple" or not args.runtime_layer):
        parser.error("--apple-boot-seed requires layered native VZ")
    return args


class Host:
    def __init__(self, args, slots=3, pool=True, *, target=0, max_resets=None, temp_dir="/tmp"):
        self.temp = tempfile.TemporaryDirectory(dir=temp_dir, prefix="abx-")
        self.root = Path(self.temp.name)
        self.db = self.root / "s"
        self.socket = self.root / "api"
        self.daemon = args.daemon
        self.accel = args.accel
        default_image = {"apple": "apple-guest", "hvf-guarded": "apple-diskless"}.get(
            args.accel, args.arch
        )
        self.image_dir = args.image_dir or ROOT / ".build" / default_image
        self.digest = (self.image_dir / "digest").read_text().strip()
        self.proc = None
        self.args = [
            self.daemon,
            "serve",
            "--state-dir",
            self.db,
            "--socket",
            self.socket,
            "--arch",
            args.arch,
            "--image-dir",
            self.image_dir,
            "--image-digest",
            self.digest,
            "--accel",
            args.accel,
            "--max-slots",
            str(slots),
            "--host-memory-mib",
            str(slots * 768),
        ]
        if args.cgroup_root:
            self.args += ["--cgroup-root", args.cgroup_root]
        if args.dev:
            self.args += ["--dev"]
        self.snapshot = pool
        if pool:
            self.args += ["--allow-snapshot-reuse"]
        if args.accel == "apple":
            self.args += ["--apple-worker", args.worker.resolve()]
            if pool:
                self.args.append("--template-pool")
        elif args.accel == "hvf-guarded":
            executable = shutil.which("qemu-system-aarch64")
            if not executable:
                raise RuntimeError("missing qemu-system-aarch64")
            # Test-only trust root. Operators must supply their own expected hash.
            self.qemu = Path(executable).resolve()
            self.qemu_hash = sha256(self.qemu.read_bytes()).hexdigest()
            backend = os.environ.get("GUARDED_HVF") or shutil.which("guarded-hvf")
            if not backend:
                raise RuntimeError("set GUARDED_HVF to a trusted GuardedHVF v1 protocol binary")
            self.backend = Path(backend).resolve(strict=True)
            self.backend_hash = sha256(self.backend.read_bytes()).hexdigest()
            self.backend_report = json.loads(
                subprocess.check_output([self.backend, "check-v1", self.qemu], env={}, timeout=10)
            )
            self.args += [
                "--qemu",
                self.qemu,
                "--hvf-qemu-sha256",
                self.qemu_hash,
                "--hvf-backend",
                self.backend,
                "--hvf-backend-sha256",
                self.backend_hash,
                "--hvf-runtime-sha256",
                self.backend_report["runtime_sha256"],
                "--hvf-policy-sha256",
                self.backend_report["policy_sha256"],
            ]
        if args.accel in ("apple", "hvf-guarded") and args.runtime_layer:
            self.args.append("--apple-runtime-layer")
        if getattr(args, "apple_boot_seed", False):
            self.args.append("--apple-boot-seed")
        if target:
            self.args += ["--warm-target", str(target)]
        if max_resets:
            self.args += ["--max-snapshot-resets", str(max_resets)]
        self.profile = dict(
            image=self.digest,
            reuse="global",
            isolation="microvm",
            sharing="exclusive",
            guest_memory="512MiB",
            network="none",
            vcpus=1,
        )

    def provision(
        self, name, allow=True, *, principal=None, snapshot=None, networks=(), resources=False
    ):
        if snapshot is None:
            snapshot = allow and self.snapshot
        subprocess.run(
            [
                self.daemon,
                "provision",
                "--state-dir",
                self.db,
                "--principal",
                principal or name,
                "--out",
                self.root / name,
            ]
            + (["--global"] if allow else [])
            + (["--allow-snapshot-reuse"] if snapshot else [])
            + (["--allow-resource-policy"] if resources else [])
            + [item for name in networks for item in ("--allow-network", name)],
            check=True,
        )
        return self.client(name)

    def client(self, name):
        return Client(self.socket, (self.root / name).read_text().strip())

    def env(self, name):
        return {
            **os.environ,
            "AGENTBOX_TOKEN_FILE": str(self.root / name),
            "AGENTBOX_SOCKET": str(self.socket),
            "PYTHONPATH": str(SDK),
            "AGENTBOX_IMAGE_DIGEST": self.digest,
            "AGENTBOX_GROUP_MEMORY": "2304MiB",
        }

    def start(self):
        self.proc = subprocess.Popen(self.args)
        until = time.monotonic() + 30
        while time.monotonic() < until and self.proc.poll() is None:
            with socket.socket(socket.AF_UNIX) as sock:
                try:
                    sock.connect(str(self.socket))
                    return
                except (FileNotFoundError, ConnectionRefusedError):
                    time.sleep(0.03)
        raise RuntimeError(f"server unavailable ({self.proc.poll()})")

    def crash(self):
        self.proc.send_signal(signal.SIGKILL)
        self.proc.wait(10)

    def inspect(self):
        return json.loads(subprocess.check_output([self.daemon, "inspect", "--state-dir", self.db]))

    def pool_status(self):
        return json.loads(
            subprocess.check_output([self.daemon, "pool-status", "--state-dir", self.db])
        )

    def audit(self):
        data = subprocess.check_output([self.daemon, "audit", "--state-dir", self.db])
        return [json.loads(row) for row in data.splitlines()]

    def verify_history(self, snapshot, *, empty=False):
        """Use at a stable barrier, since inspect and replay read two snapshots."""
        command = [sys.executable, ROOT / "tools/check_ledger.py", self.db / "ledger.sqlite"]
        if empty:
            command.append("--require-empty")
        checked = subprocess.run(command, stdout=subprocess.PIPE, check=False)
        cpu = snapshot["settled_cpu_us"]
        assert checked.returncode == (2 if cpu["unknown_intervals"] else 0)
        report = json.loads(checked.stdout)
        assert report["reservations"] == snapshot["created"]
        assert report["verified_resets"] == snapshot["reset_verified"]
        assert report["active_reservations"] == snapshot["slots"]
        if "groups_vcpus" in snapshot:
            assert report["groups_vcpus"] == snapshot["groups_vcpus"]
            assert report["pool_vcpus"] == snapshot["pool_vcpus"]
        assert report["groups_mib"] == snapshot["groups_mib"]
        assert report["pool_mib"] == snapshot["pool_mib"]
        assert report["measured_group_cpu_us"] == cpu["groups"]
        assert report["measured_pool_cpu_us"] == cpu["pool"]
        assert report["unknown_intervals"] == cpu["unknown_intervals"]
        return report

    def __enter__(self):
        try:
            self.start()
        except BaseException:
            self.__exit__(None, None, None)
            raise
        return self

    def __exit__(self, exc_type, exc, tb):
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            if self.proc.wait(30) != 0 and exc is None:
                raise AssertionError("daemon did not finish cleanup")
        if self.db.exists() and any((self.db / "slots").glob("*")):
            raise AssertionError("unconfirmed slot teardown")
        self.temp.cleanup()
