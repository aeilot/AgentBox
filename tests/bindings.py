"""Run real, external clients with one principal per language and no global access."""

import asyncio
import subprocess
from pathlib import Path

from harness import ROOT, Host, options
from lifecycle import rows


def configure(parser):
    parser.add_argument("--bin-dir", type=Path, default=ROOT / "target/debug/examples")
    parser.add_argument("--node", default="node")
    parser.add_argument("--node-example", type=Path, default=ROOT / "examples/node.mjs")
    parser.add_argument("--language", choices=("go", "node", "c"), action="append")


async def check(args):
    with Host(args, slots=1, pool=False) as host:
        for language in args.language or ("go", "node", "c"):
            client = host.provision(language, allow=False)
            command = (
                [args.node, args.node_example]
                if language == "node"
                else [args.bin_dir / f"agentbox-{language}"]
            )
            before = host.inspect()["created"]
            data = bytes(range(256)) * 1024
            result = await asyncio.to_thread(
                subprocess.run,
                command,
                input=data,
                capture_output=True,
                timeout=155,
                env=host.env(language),
            )
            assert result.returncode == 17, (language, result.returncode, result.stderr[:2048])
            assert result.stdout == data and result.stderr == b"diagnostic\n", language
            assert not await client.groups()
            report = host.inspect()
            assert report["created"] == report["destroyed"] == before + 1
            assert not report["reserved_mib"] and not report["slots"]
            if not args.dev:
                assert not report["settled_cpu_us"]["unknown_intervals"]
            assert not rows(host, "quarantine")
            host.verify_history(report, empty=True)
            print(f"PASS  {language} client, private VM, 256 KiB binary echo, exit 17, reclaimed")


if __name__ == "__main__":
    asyncio.run(check(options(configure)))
