#!/usr/bin/env python3
"""Build the native VZ worker and record what the binary was made from.

A comparison of two workers is only as good as the identity of each side. HEAD
says nothing about a local binary, so the record names the exact source bytes,
flags and toolchain, and is rejected unless it matches the signed executable.
"""

import argparse
import json
import plistlib
import re
import subprocess
from hashlib import sha256
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SOURCES = (
    "apple/Sources/AgentBoxApple/Worker.swift",
    "apple/Native/Native.swift",
    "apple/virtualization.entitlements",
)
# The reviewed recipe in apple/README.md. The output name feeds the ad hoc
# signing identifier, so a fixed name keeps identical inputs bit identical.
NAME = "worker"
FLAGS = (
    "-swift-version",
    "6",
    "-Osize",
    "-parse-as-library",
    "-target",
    "arm64-apple-macosx26.0",
    "-Xlinker",
    "-dead_strip",
)
ENTITLEMENTS = {"com.apple.security.virtualization": True}
RECORD = {
    "schema",
    "sha256",
    "base_commit",
    "modified",
    "sources",
    "flags",
    "compiler",
    "sdk",
    "entitlements",
}


def digest(path):
    return sha256(Path(path).read_bytes()).hexdigest()


def output(*command):
    return subprocess.check_output(command, text=True, stderr=subprocess.DEVNULL).strip()


def entitlements(binary):
    raw = subprocess.check_output(
        ["codesign", "-d", "--entitlements", "-", "--xml", binary], stderr=subprocess.DEVNULL
    )
    return plistlib.loads(raw)


def build(source, directory, extra=()):
    """`source` is a tree with the three inputs. It may be an edited copy."""
    source, directory = Path(source).resolve(strict=True), Path(directory)
    directory.mkdir(parents=True)
    binary = directory / NAME
    flags = [*FLAGS, *extra]
    inputs = [source / name for name in SOURCES]
    before = {name: digest(path) for name, path in zip(SOURCES, inputs, strict=True)}
    subprocess.run(["xcrun", "swiftc", *flags, *inputs[:2], "-o", binary], check=True)
    subprocess.run(["strip", "-u", "-r", binary], check=True)
    subprocess.run(
        ["codesign", "--force", "--sign", "-", "--entitlements", inputs[2], binary], check=True
    )
    if before != {name: digest(path) for name, path in zip(SOURCES, inputs, strict=True)}:
        raise RuntimeError("sources changed during the build")
    commit = output("git", "-C", ROOT, "rev-parse", "HEAD")
    modified = [
        name
        for name in SOURCES
        if before[name]
        != sha256(
            subprocess.check_output(["git", "-C", ROOT, "show", f"{commit}:{name}"])
        ).hexdigest()
    ]
    record = dict(
        schema=1,
        sha256=digest(binary),
        base_commit=commit,
        modified=modified,
        sources=before,
        flags=flags,
        compiler=output("xcrun", "swiftc", "--version").splitlines()[0],
        sdk=" ".join(
            output("xcrun", "--sdk", "macosx", f"--show-sdk-{key}")
            for key in ("version", "build-version")
        ),
        entitlements=entitlements(binary),
    )
    with (directory / f"{NAME}.json").open("x") as stream:
        print(json.dumps(record, indent=2), file=stream)
    return describe(binary)


def describe(binary):
    """Return the build record after checking it against the executable itself."""
    binary = Path(binary).resolve(strict=True)
    path = binary.with_name(binary.name + ".json")
    if not path.is_file():
        raise ValueError(f"no build record for {binary.name}. Use tools/build_vz_worker.py")
    record = json.loads(path.read_text())
    subprocess.run(["codesign", "--verify", "--strict", binary], check=True)
    if record.get("sha256") != digest(binary) or record.get("entitlements") != entitlements(binary):
        raise ValueError("the build record describes a different worker")
    check_record(record)
    return record


def check_record(record):
    """Shared with the offline reporter. Uses no local tools."""
    hashes = record.get("sources") if isinstance(record, dict) else None
    if not (
        isinstance(hashes, dict)
        and set(record) == RECORD
        and record["schema"] == 1
        and set(hashes) == set(SOURCES)
        and all(
            isinstance(v, str) and re.fullmatch(r"[0-9a-f]{64}", v)
            for v in (record["sha256"], *hashes.values())
        )
        and re.fullmatch(r"[0-9a-f]{40}", record["base_commit"])
        and set(record["modified"]) <= set(SOURCES)
        and record["flags"]
        and all(isinstance(v, str) for v in record["flags"])
        and record["compiler"]
        and record["sdk"]
    ):
        raise ValueError("incomplete worker build record")
    if record["entitlements"] != ENTITLEMENTS:
        raise ValueError("the worker must hold only the virtualization entitlement")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=ROOT, help="tree with an apple directory")
    parser.add_argument("--output", type=Path, required=True, help="new directory")
    parser.add_argument("--swift-flag", action="append", default=[])
    args = parser.parse_args()
    print(json.dumps(build(args.source, args.output, args.swift_flag), indent=2))
