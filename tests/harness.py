"""Dedicated temporary service for real-VM integration tests. No production state is used."""

import argparse
import json
import os
import platform
import signal
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SDK = ROOT / "sdk/python"
sys.path.insert(0, str(SDK))
from agentbox import AgentBoxError, Client, Group, Workspace  # noqa: E402

__all__ = ["AgentBoxError", "Client", "Group", "Host", "ROOT", "Workspace", "options"]


def options(extend=None):
    if not __debug__:
        raise SystemExit("assertions must be enabled for live acceptance tests")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--arch", default={"arm64": "aarch64"}.get(platform.machine(), platform.machine())
    )
    parser.add_argument("--daemon", type=Path, default=ROOT / "target/debug/agentboxd")
    parser.add_argument("--accel", choices=["kvm", "hvf", "tcg"], default="kvm")
    parser.add_argument("--dev", action="store_true")
    parser.add_argument("--cgroup-root", type=Path)
    parser.add_argument("--image-dir", type=Path)
    parser.add_argument("--pipeline", type=Path, default=ROOT / "examples/ai_pipeline.py")
    parser.add_argument("--rounds", type=int, default=20, help="only for soak.py")
    if extend:
        extend(parser)
    return parser.parse_args()


class Host:
    def __init__(self, args, slots=3, pool=True, *, target=0, max_resets=None, temp_dir="/tmp"):
        self.temp = tempfile.TemporaryDirectory(dir=temp_dir, prefix="abx-")
        self.root = Path(self.temp.name)
        self.db = self.root / "s"
        self.socket = self.root / "api"
        self.daemon = args.daemon
        self.image_dir = args.image_dir or ROOT / ".build" / args.arch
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
