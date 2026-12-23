#!/usr/bin/env python3
"""Optional live control run of the original BoxLite demo in an isolated BOXLITE_HOME."""

import argparse
import hashlib
import os
import runpy
import subprocess
import sys
import tempfile
from importlib.metadata import version
from pathlib import Path

ROUTER_SHA256 = "f60f5a92c514fa54f610fda6288fc6e14326bb268bbf60322785aaa4ba0d7719"


def observe(original):
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from verify_migration import read_upstream

    read_upstream(Path(original))
    from boxlite.orchestration import box_runtime

    router = Path(box_runtime.__file__)
    if hashlib.sha256(router.read_bytes()).hexdigest() != ROUTER_SHA256:
        raise SystemExit("unexpected BoxLite router version")
    events = []

    def trace(frame, event, arg):
        if event != "call" or frame.f_code.co_filename != str(router):
            return
        method = frame.f_code.co_name
        msg = frame.f_locals.get("msg", {})
        if method == "_handle_response":
            result = msg.get("result", {})
            if result.get("passed") is True:
                events.append("passed")
            if result.get("approved") is True:
                events.append("approved")
        elif method == "_handle_publish" and msg.get("event") == "pipeline_complete":
            if msg.get("data", {}).get("status") == "success":
                events.append("success")

    sys.setprofile(trace)
    try:
        runpy.run_path(str(original), run_name="__main__")
    finally:
        sys.setprofile(None)
    # A Python coroutine produces a call event on each resume.
    if list(dict.fromkeys(events)) != ["passed", "approved", "success"]:
        raise SystemExit(f"unexpected original pipeline result: {events!r}")
    print("PASS  original BoxLite demo, passed → approved → pipeline_complete=success")


def main():
    from verify_migration import read_upstream

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--upstream", type=Path, help="pinned host.py for offline source lookup")
    args = parser.parse_args()
    if version("boxlite") != "0.17.1" or version("cloudpickle") != "3.1.3":
        raise SystemExit("install boxlite==0.17.1 cloudpickle==3.1.3 in a separate environment")
    source = read_upstream(args.upstream)
    with tempfile.TemporaryDirectory(prefix="abx-ref-", dir="/tmp") as home:
        path = Path(home) / "host.py"
        path.write_bytes(source)
        env = {
            "HOME": home,
            "BOXLITE_HOME": str(Path(home) / "bl"),
            "PATH": os.environ["PATH"],
            "LANG": "C.UTF-8",
        }
        subprocess.run(
            [sys.executable, "-IBu", Path(__file__).resolve(), "--observe", path],
            env=env,
            cwd=home,
            timeout=420,
            check=True,
        )


if __name__ == "__main__":
    if sys.argv[1:2] == ["--observe"]:
        observe(sys.argv[2])
    else:
        main()
