#!/usr/bin/env python3
"""Verify the pinned source, exact caller patch and all five business handlers."""

import argparse
import ast
import hashlib
import subprocess
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
COMMIT = "911b12897b92ffbc34fd0d07bc355cc743e23652"
FILE = "examples/python/07_advanced/ai_pipeline/host.py"
SHA256 = "881ac7513e394a0a075ab9c7f152a90613cbbbea624f6d25b959ac107d5cbbb0"


def handlers(source):
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == "boxlite_runtime":
            node.module = "agentbox_guest"
    return {
        n.name: ast.dump(n)
        for n in ast.walk(tree)
        if isinstance(n, ast.FunctionDef) and n.decorator_list
    }


def read_upstream(path):
    if path:
        original = path.read_bytes()
    else:
        url = f"https://raw.githubusercontent.com/boxlite-ai/boxlite/{COMMIT}/{FILE}"
        original = subprocess.check_output(
            ["curl", "-fsSL", "--proto", "=https", "--max-time", "30", "--retry", "2", url]
        )
    if hashlib.sha256(original).hexdigest() != SHA256:
        raise SystemExit("unexpected upstream host.py digest")
    return original


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--upstream", type=Path, help="pinned host.py for offline verification")
    args = parser.parse_args()
    original = read_upstream(args.upstream)
    with tempfile.TemporaryDirectory() as tmp:
        caller = Path(tmp) / FILE
        caller.parent.mkdir(parents=True)
        caller.write_bytes(original)
        subprocess.run(["git", "apply", ROOT / "docs/ai-pipeline.patch"], cwd=tmp, check=True)
        migrated = caller.read_bytes()
    if migrated != (ROOT / "examples/ai_pipeline.py").read_bytes():
        raise SystemExit("patch result differs from the executable example")
    baseline = handlers(original)
    if len(baseline) != 5 or baseline != handlers(migrated):
        raise SystemExit("upstream role handlers changed")
    print(f"PASS  {COMMIT[:12]}, patch matches, all five handlers preserved")


if __name__ == "__main__":
    main()
