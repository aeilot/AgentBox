#!/usr/bin/env python3
"""Prepare only our own delegated subtree. Keep the systemd unit alive across daemon crashes."""

import os
import signal
import subprocess
import sys
import time
from collections import deque
from pathlib import Path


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
    child = None
    restarts = deque()

    def stop(_signum, _frame):
        nonlocal stopping
        stopping = True
        if child and child.poll() is None:
            child.terminate()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    while not stopping:
        child = subprocess.Popen(command)
        if stopping:
            child.terminate()
        status = child.wait()
        if stopping or status == 0:
            return status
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
    if len(sys.argv) < 3 or sys.argv[1] not in ("run", "service"):
        raise SystemExit("usage: delegated.py {run|service} COMMAND [ARGS...]")
    command = sys.argv[2:] + ["--cgroup-root", str(delegated_root())]
    if sys.argv[1] == "service":
        return supervise(command)
    os.execvp(command[0], command)


if __name__ == "__main__":
    sys.exit(main())
