"""Run one short, balanced Apple Silicon comparison, one active backend at a time."""

import argparse
import json
import subprocess
import sys
from pathlib import Path

from harness import ROOT, apple_options

sys.path.insert(0, str(ROOT / "tools"))
from report_apple_bench import summarize_suite  # noqa: E402


def trials():
    yield "cold", ["--mode", "none", "--rounds", "12"]
    for count in (2, 4, 8):
        for mode in ("none", "cycle"):
            for order in ("ab", "ba"):
                yield (
                    f"{mode}_{count}_{order}",
                    [
                        "--mode",
                        mode,
                        "--rounds",
                        str(count),
                        "--contiguous",
                        *(["--boxlite-first"] if order == "ba" else []),
                    ],
                )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--prefix", required=True, help="new identifier for all 13 trials")
    parser.add_argument("--accel", required=True, choices=("apple", "hvf-guarded"))
    parser.add_argument("--image-dir", type=Path, required=True)
    parser.add_argument(
        "--daemon", type=Path, default=ROOT / ".build/boxlite-bench/target/release/agentboxd"
    )
    apple_options(parser)
    args = parser.parse_args()
    base = ROOT / ".build/boxlite-bench"
    if not __debug__ or not args.prefix.isidentifier():
        parser.error("enable assertions and choose a new identifier")
    if any((base / f"{args.prefix}_{label}.json").exists() for label, _ in trials()):
        parser.error("a trial already exists for this prefix")
    command = [
        sys.executable,
        "-B",
        ROOT / "tests/apple_boxlite.py",
        "--accel",
        args.accel,
        "--daemon",
        args.daemon.resolve(),
        "--image-dir",
        args.image_dir.resolve(),
        *(["--worker", args.worker.resolve()] if args.accel == "apple" else []),
        *(["--runtime-layer"] if args.runtime_layer else []),
        *(["--apple-boot-seed"] if args.apple_boot_seed else []),
    ]
    runs = []
    for name, options in trials():
        label = f"{args.prefix}_{name}"
        print(label, file=sys.stderr, flush=True)
        subprocess.run(
            [*command, "--label", label, *options], cwd=ROOT, stdout=sys.stderr, check=True
        )
        runs.append(json.loads((base / f"{label}.json").read_text()))
    print(json.dumps(summarize_suite(runs), indent=2))


if __name__ == "__main__":
    main()
