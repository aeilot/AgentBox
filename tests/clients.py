"""Both SDKs and the public quickstart run against the same private VM service."""

import subprocess
import sys

from harness import ROOT, Host, options


def main():
    args = options()
    with Host(args, slots=2, pool=False) as host:
        host.provision("example", allow=False)
        env = host.env("example")
        subprocess.run(
            [sys.executable, ROOT / "examples/hello.py"], env=env, check=True, timeout=90
        )
        subprocess.run([args.daemon.parent / "examples/hello"], env=env, check=True, timeout=90)
        readme = (ROOT / "README.md").read_text()
        snippet = readme.split("```python\n")[1].split("\n```")[0]
        sample = subprocess.run(
            [sys.executable, "-c", snippet],
            env=env,
            check=True,
            stdout=subprocess.PIPE,
            timeout=120,
        )
        assert sample.stdout == b"45\n" and host.inspect()["artifact_bytes"] == 0
        mixed = subprocess.check_output(
            [sys.executable, ROOT / "examples/mixed_group.py"], env=env, timeout=120
        )
        assert mixed == b"3 Agents on 2 VMs\nVerified total 60\nReserved bytes 0\n", mixed
        assert host.inspect()["artifact_bytes"] == 0
        host.verify_history(host.inspect(), empty=True)
        audit = host.audit()
        assert len([r for r in audit if r["kind"] == "destroyed"]) == 6
        assert all(not r["details"]["reusable"] for r in audit if r["kind"] == "reserve")
        assert not any(r["kind"] == "reset_ok" for r in audit)
        print("PASS  Python and Rust SDKs, README printed 45, 3 Agents on 2 VMs, 6 VMs destroyed")


if __name__ == "__main__":
    main()
