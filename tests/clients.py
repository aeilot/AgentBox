"""Both SDKs run against the same one-shot-only daemon."""

import subprocess
import sys

from harness import ROOT, Host, options


def main():
    args = options()
    with Host(args, slots=1, pool=False) as host:
        host.provision("example", allow=False)
        env = host.env("example")
        subprocess.run(
            [sys.executable, ROOT / "examples/hello.py"], env=env, check=True, timeout=90
        )
        subprocess.run([args.daemon.parent / "examples/hello"], env=env, check=True, timeout=90)
        audit = host.audit()
        assert len([r for r in audit if r["kind"] == "destroyed"]) == 2
        assert all(not r["details"]["reusable"] for r in audit if r["kind"] == "reserve")
        assert not any(r["kind"] == "reset_ok" for r in audit)
        print("PASS  Python and standalone Rust clients, 2 fresh VMs destroyed")


if __name__ == "__main__":
    main()
