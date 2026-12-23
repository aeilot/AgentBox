"""Run one authenticated virtual display as the lease UID in a service cgroup."""

import os
import secrets
import select
import subprocess
import sys
import time
from pathlib import Path

DISPLAY = ":97"
PRIVATE = Path("/tmp/agentbox-display")
AUTH = PRIVATE / "authority"


def start(width: int, height: int, command: list[str]):
    if not (320 <= width <= 1920 and 240 <= height <= 1080):
        raise ValueError("invalid geometry")
    PRIVATE.mkdir(mode=0o700)
    AUTH.touch(mode=0o600)
    os.environ.update(DISPLAY=DISPLAY, XAUTHORITY=str(AUTH))
    cookie = secrets.token_hex(16)
    subprocess.run(["xauth", "-q"], input=f"add {DISPLAY} . {cookie}\n".encode(), check=True)
    reader, notify = os.pipe()
    display = subprocess.Popen(
        [
            "Xvfb",
            DISPLAY,
            "-displayfd",
            str(notify),
            "-noreset",
            "-nolisten",
            "tcp",
            "-auth",
            str(AUTH),
            "-screen",
            "0",
            f"{width}x{height}x24",
            "-fp",
            "built-ins",
        ],
        pass_fds=(notify,),
    )
    os.close(notify)
    with os.fdopen(reader, "rb") as ack:
        if (
            not select.select([ack], [], [], 10)[0]
            or ack.readline(12).strip() != DISPLAY[1:].encode()
        ):
            raise RuntimeError("display did not start on the expected socket")
    result = subprocess.run(
        ["xdotool", "getdisplaygeometry"], capture_output=True, timeout=5, check=True
    )
    if result.stdout.split() != [str(width).encode(), str(height).encode()]:
        raise RuntimeError("incorrect display dimensions")
    manager = subprocess.Popen(["fluxbox", "-display", DISPLAY])
    app = subprocess.Popen(command) if command else None
    print("agentbox-display-ready", flush=True)
    # The supervisor owns the whole cgroup. No X client or child survives exit.
    while manager.poll() is None and display.poll() is None:
        if app is not None and app.poll() is not None:
            return app.returncode
        time.sleep(0.1)
    return 1


if __name__ == "__main__":
    raise SystemExit(start(int(sys.argv[1]), int(sys.argv[2]), sys.argv[3:]))
