#!/usr/bin/env python3
"""Prepare only our own delegated subtree. Keep the systemd unit alive across daemon crashes."""

import os
import signal
import socket
import struct
import subprocess
import sys
import time
from collections import deque
from pathlib import Path


def peer(path: str, parent: int) -> int:
    with socket.socket(socket.AF_UNIX) as client:
        client.settimeout(2)
        client.connect(path)
        data = client.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
    pid, uid, _ = struct.unpack("3i", data)
    if pid <= 1 or uid != os.geteuid() or not uid:
        raise RuntimeError("unexpected control-plane UID")
    stat = Path(f"/proc/{pid}/stat").read_text()
    if int(stat.rsplit(") ", 1)[1].split()[1]) != parent:
        raise RuntimeError("control plane does not belong to this supervisor")
    return pid


def reload_daemon(parent: int, path: str) -> int:
    # systemd must not report a successful reload until the new listener has
    # completed startup reconciliation. Pin the supervisor before checking its child.
    if parent <= 1:
        raise RuntimeError("invalid supervisor")
    fd = os.pidfd_open(parent)
    try:
        old = peer(path, parent)
        signal.pidfd_send_signal(fd, signal.SIGUSR1)
        until = time.monotonic() + 40
        while time.monotonic() < until:
            try:
                if peer(path, parent) != old:
                    return 0
            except (FileNotFoundError, ConnectionRefusedError, ConnectionResetError):
                pass
            time.sleep(0.1)
        raise RuntimeError("control plane did not resume after handoff")
    finally:
        os.close(fd)


def delegated_root() -> Path:
    if os.geteuid() == 0:
        raise RuntimeError("use a dedicated unprivileged systemd service user")
    entries = Path("/proc/self/cgroup").read_text().splitlines()
    (group,) = [line[3:] for line in entries if line.startswith("0::")]
    if not group.startswith("/") or ".." in Path(group).parts:
        raise RuntimeError("invalid cgroup path")
    current = Path("/sys/fs/cgroup") / group.lstrip("/")
    if current.name != "control" or current.parent == Path("/sys/fs/cgroup"):
        raise RuntimeError("expected Delegate=yes and DelegateSubgroup=control")
    root = current.parent
    if root.stat().st_uid != os.geteuid() or (root / "cgroup.procs").read_text().strip():
        raise RuntimeError("expected an empty delegated parent owned by this service")
    slots = root / "slots"
    slots.mkdir(exist_ok=True)
    for directory in (root, slots):
        control = directory / "cgroup.subtree_control"
        missing = {"cpu", "memory", "pids"} - set(control.read_text().split())
        if missing:
            control.write_text(" ".join("+" + name for name in sorted(missing)))
    return slots


def supervise(command: list[str]) -> int:
    # systemd KillMode=mixed only signals the main process on a normal stop.
    # A control-plane crash should not end the unit containing all its workers.
    stopping = False
    restarting = False
    child = None
    restarts = deque()

    def stop(_signum, _frame):
        nonlocal stopping
        stopping = True
        if child and child.poll() is None:
            child.terminate()

    def handoff(_signum, _frame):
        nonlocal restarting
        if not stopping and not restarting and child and child.poll() is None:
            restarting = True
            child.send_signal(signal.SIGUSR1)

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    signal.signal(signal.SIGUSR1, handoff)
    while not stopping:
        restarting = False
        child = subprocess.Popen(command)
        if stopping:
            child.terminate()
        status = child.wait()
        if stopping:
            return status
        if status == 0:
            if restarting:
                continue
            return 0
        now = time.monotonic()
        while restarts and now - restarts[0] > 60:
            restarts.popleft()
        if len(restarts) >= 3:
            return 1
        restarts.append(now)
        print(f"agentboxd exited ({status}), restarting control plane", file=sys.stderr)
        time.sleep(1)
    return 0


def main() -> int:
    if len(sys.argv) == 4 and sys.argv[1] == "reload":
        return reload_daemon(int(sys.argv[2]), sys.argv[3])
    if len(sys.argv) < 3 or sys.argv[1] not in ("run", "service"):
        raise SystemExit("usage: delegated.py {run|service} COMMAND [ARGS...] or reload PID SOCKET")
    command = sys.argv[2:] + ["--cgroup-root", str(delegated_root())]
    if sys.argv[1] == "service":
        return supervise(command)
    os.execvp(command[0], command)


if __name__ == "__main__":
    sys.exit(main())
