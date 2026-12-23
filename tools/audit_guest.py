#!/usr/bin/env python3
"""Compare locked Alpine archives with published fixes. Runs offline with native apk-tools."""

import argparse
import hashlib
import io
import json
import subprocess
import tarfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def metadata(path, expected):
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != expected:
        raise ValueError(f"checksum mismatch for {path.name}")
    with tarfile.open(fileobj=io.BytesIO(raw), mode="r:gz") as archive:
        info = archive.extractfile(".PKGINFO").read().decode().splitlines()
    fields = dict(line.split(" = ", 1) for line in info if " = " in line)
    if path.name != f"{fields['pkgname']}-{fields['pkgver']}.apk":
        raise ValueError(f"unexpected package identity in {path.name}")
    return fields["origin"], fields["pkgver"]


def precedes(apk, version, fixed):
    comparison = subprocess.check_output(
        [apk, "version", "-t", version, fixed], text=True, timeout=5
    ).strip()
    if comparison not in {"<", "=", ">"}:
        raise ValueError("apk version comparison failed")
    return comparison == "<"


def inventory(archives):
    origins = {}
    for path, checksum in archives:
        name, version = metadata(path, checksum)
        if origins.setdefault(name, version) != version:
            raise ValueError(f"mixed versions for {name}")
    return origins


def compare(apk, origins, db):
    fixes = {item["pkg"]["name"]: item["pkg"]["secfixes"] for item in db["packages"]}
    behind = []
    comparisons = 0
    for name, version in origins.items():
        for fixed in fixes.get(name, {}):
            comparisons += 1
            if precedes(apk, version, fixed):
                behind.append({"origin": name, "installed": version, "fix": fixed})
    return {
        "origins": origins,
        "fix_versions_checked": comparisons,
        "origins_without_entries": sorted(set(origins) - set(fixes)),
        "behind": behind,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, required=True, help="Alpine secdb main.json")
    parser.add_argument("--cache", type=Path, default=ROOT / ".build/downloads")
    parser.add_argument("--apk", default="apk")
    parser.add_argument("--arch", choices=["aarch64", "x86_64"], required=True)
    args = parser.parse_args()
    lock = json.loads((ROOT / "guest/packages.lock.json").read_text())
    raw = args.database.read_bytes()
    db = json.loads(raw)
    if (db["distroversion"], db["reponame"]) != (lock["release"], "main") or args.arch not in db[
        "archs"
    ]:
        raise SystemExit("wrong distribution, repository or architecture")
    packages = lock[args.arch]
    origins = inventory(
        (args.cache / args.arch / file, digest) for file, digest in packages.items()
    )
    report = compare(args.apk, origins, db)
    report.update(
        arch=args.arch,
        archives=len(packages),
        release=lock["release"],
        database_sha256=hashlib.sha256(raw).hexdigest(),
    )
    print(json.dumps(report, sort_keys=True))
    if report["behind"]:
        raise SystemExit("locked package older than a published fix")


if __name__ == "__main__":
    main()
