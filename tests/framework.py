"""Run from a separate installed wheel and the upstream Pydantic AI contracts."""

import json
import subprocess
import sys
from pathlib import Path

from harness import ROOT, Host, options


def arguments(parser):
    parser.add_argument("--application-python", type=Path, default=Path(sys.executable))
    parser.add_argument("--contracts", action="store_true")


def main():
    args = options(arguments)
    with Host(args, slots=2, pool=False) as host:
        host.provision("application", allow=False)
        env = host.env("application")
        env.pop("PYTHONPATH")

        def run(*command):
            return subprocess.run(
                [args.application_python, "-IBu", *command],
                env=env,
                cwd=host.root,
                check=True,
                timeout=280,
                stdout=subprocess.PIPE,
            ).stdout

        run("-c", "import agentbox; assert 'site-packages' in agentbox.__file__")
        data = json.loads(run(ROOT / "examples/workspace_migration.py"))
        assert data["before"] == 1 and data["after"] == 0
        assert (
            data["library_sha256"]
            == "1c3eafab9aa411fd3674bb233f9447d5e0d8b808c79c2b22fe7d721729c30f46"
        )
        assert data["restored"] and data["destroyed"]
        report = host.inspect()
        assert report["created"] == report["destroyed"] == 2
        assert report["workspace"]["bytes"] == 0
        print("PASS  installed wheel on two VMs", json.dumps(data, sort_keys=True))
        print(run(ROOT / "tests/framework_cases.py").decode(), end="")
        if args.contracts:
            subprocess.run(
                [
                    args.application_python,
                    "-IBu",
                    "-m",
                    "pytest",
                    "-q",
                    "-p",
                    "no:cacheprovider",
                    # No persistent links or FIFOs. Single-command VMs cannot poll
                    # a file concurrently with their own foreground process.
                    "-k",
                    "not (symlink or fifo or background_child or cancellation_stops_foreground)",
                    "--tb=short",
                    "--disable-warnings",
                    ROOT / "tests/framework_contracts.py",
                ],
                env=env,
                cwd=host.root,
                timeout=300,
                check=True,
            )
        report = host.inspect()
        assert report["workspace"]["bytes"] == report["slots"] == 0
        assert report["created"] == report["destroyed"]
        assert (
            json.loads(
                run(
                    "-c",
                    "import asyncio, json; from agentbox import Client; "
                    "print(json.dumps(asyncio.run(Client.from_env().groups())))",
                )
            )
            == []
        )
        host.verify_history(report, empty=True)
        print("PASS  framework removed every Group and reclaimed all private leases")


if __name__ == "__main__":
    main()
