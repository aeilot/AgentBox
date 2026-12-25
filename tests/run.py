#!/usr/bin/env python3
"""Run all real-VM acceptance tests. Each suite owns an isolated service and temporary state."""

import subprocess
import sys
from pathlib import Path


def main():
    if not __debug__:
        raise SystemExit("assertions must be enabled for the acceptance suite")
    tests = Path(__file__).resolve().parent
    for name in (
        "clients",
        "blocking",
        "cli",
        "context",
        "files",
        "workspaces",
        "archives",
        "volumes",
        "profiles",
        "resources",
        "oci",
        "sessions",
        "shared",
        "jobs",
        "network",
        "remote",
        "pipeline",
        "lifecycle",
        "accounting",
        "messages",
        "faults",
        "interruptions",
        "policies",
        "contention",
        "refill",
        "recovery",
    ):
        print(f"Running {name}", flush=True)
        subprocess.run([sys.executable, "-u", tests / f"{name}.py", *sys.argv[1:]], check=True)


if __name__ == "__main__":
    main()
