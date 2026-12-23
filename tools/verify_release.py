#!/usr/bin/env python3
"""Check a complete set of trusted release builds against the checked-out commit."""

import argparse
import io
import json
import tarfile
import tomllib
import zipfile
from email.parser import BytesParser
from pathlib import Path

from check_endurance import PLANS, verify_file
from package_release import PAYLOAD, ROOT, manifest, output, sha256

MACHINES = {"aarch64": 183, "x86_64": 62}  # ELF e_machine
SDK = ROOT / "sdk/python"


def require(condition, message):
    if not condition:
        raise ValueError(message)


def host_archive(data, arch, version, commit):
    prefix = f"agentbox-{version}-linux-{arch}/"
    files = {}
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as archive:
        for member in archive:
            path = member.name.removeprefix(prefix)
            safe = (
                member.name.startswith(prefix)
                and member.isfile()
                and path not in files
                and all(part not in ("", ".", "..") for part in path.split("/"))
                and (
                    path in (*PAYLOAD, "agentboxd", "release.json", "SHA256SUMS")
                    or path.startswith("licenses/")
                )
            )
            require(safe, f"unexpected archive member {member.name}")
            require(member.mode == (0o755 if path == "agentboxd" else 0o644), f"mode of {path}")
            files[path] = archive.extractfile(member).read()
    require(files.pop("SHA256SUMS") == manifest(files), f"{arch} inner checksums differ")
    for path in PAYLOAD:
        require(files[path] == (ROOT / path).read_bytes(), f"different source file {path}")
    binary = files["agentboxd"]
    require(
        binary[:6] == b"\x7fELF\x02\x01"
        and int.from_bytes(binary[18:20], "little") == MACHINES[arch],
        f"wrong ELF for {arch}",
    )
    target = f"{arch}-unknown-linux-musl"
    release = json.loads(files["release.json"])
    identity = {
        "version": version,
        "commit": commit,
        "arch": arch,
        "target": target,
        "daemon_sha256": sha256(binary),
        "image_digest": json.loads(files["guest/digests.json"])[arch],
    }
    for key, expected in identity.items():
        require(release[key] == expected, f"{arch} release mismatch in {key}")
    inventory = json.loads(files["licenses/cargo.json"])
    require(inventory["target"] == target and inventory["packages"], "incomplete Cargo inventory")
    require(files["licenses/rust/COPYRIGHT-library.html"], "missing Rust copyright")
    for package in inventory["packages"]:
        notices = package["notices"]
        require(
            notices and all(files.get(path) for path in notices), f"notices for {package['name']}"
        )
    return release


def wheel(data, version):
    info = f"agentbox_runtime-{version}.dist-info/"
    source = {path.relative_to(SDK).as_posix(): path for path in (SDK / "agentbox").glob("*.py")}
    source[info + "licenses/LICENSE"] = ROOT / "LICENSE"
    metadata = {"METADATA", "WHEEL", "RECORD", "entry_points.txt", "top_level.txt"}
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        expected = set(source) | {info + name for name in metadata}
        require(sorted(archive.namelist()) == sorted(expected), "unexpected wheel contents")
        for name, path in source.items():
            require(archive.read(name) == path.read_bytes(), f"different wheel file {name}")
        meta = BytesParser().parsebytes(archive.read(info + "METADATA"))
        require(meta["Name"] == "agentbox-runtime" and meta["Version"] == version, "wheel identity")
        require(meta["License-Expression"] == "MIT", "wheel license")
        require(meta.get_all("Provides-Extra") == ["pydantic-ai"], "wheel extras")
        expected = [
            'anyio<5,>=4.0; extra == "pydantic-ai"',
            'pydantic-ai-slim<3,>=2.84; extra == "pydantic-ai"',
        ]
        require(sorted(meta.get_all("Requires-Dist", [])) == expected, "wheel dependencies")
        entry = archive.read(info + "entry_points.txt").strip()
        require(entry == b"[console_scripts]\nagentbox = agentbox.cli:main", "wheel entry point")


NODE_FILES = ("package.json", "index.js", "transport.js", "index.d.ts", "README.md", "LICENSE")


def node_package(data, version):
    source = ROOT / "sdk/node"
    files = {f"package/{name}": (source / name).read_bytes() for name in NODE_FILES}
    require(files["package/LICENSE"] == (ROOT / "LICENSE").read_bytes(), "Node license")
    meta = json.loads(files["package/package.json"])
    require(meta["name"] == "agentbox-runtime" and meta["version"] == version, "Node identity")
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as archive:
        for member in archive:
            require(member.isfile() and member.name in files, "unexpected Node package member")
            require(
                archive.extractfile(member).read() == files.pop(member.name), "Node file differs"
            )
    require(not files, "incomplete Node package")


def check_evidence(folder, builds):
    """Bind both short pool runs to each archived daemon and stock Guest."""
    plans = {"aarch64": PLANS["arm45"], "x86_64": PLANS["ci45"]}
    for release in builds:
        arch = release["arch"]
        for strategy in ("replace", "snapshot"):
            log = folder / f"{arch}-{strategy}.jsonl"
            require(log.is_file() and not log.is_symlink(), f"missing evidence for {log.name}")
            try:
                env = verify_file(log, plans[arch], strategy)["environment"]
                require(env["daemon_sha256"] == release["daemon_sha256"], "daemon mismatch")
                require(env["image"] == release["image_digest"], "Guest mismatch")
                require(env["runtime_version"] == release["version"], "version mismatch")
            except (ValueError, TypeError, KeyError, IndexError) as exc:
                raise ValueError(f"invalid evidence for {log.name} ({exc})") from exc


def verify(folder, version, commit, write, evidence=None):
    hosts = {f"agentbox-{version}-linux-{arch}.tar.gz": arch for arch in MACHINES}
    client = f"agentbox_runtime-{version}-py3-none-any.whl"
    node = f"agentbox-runtime-{version}.tgz"
    expected = set(hosts) | {client, node}
    if not write:
        expected.add("SHA256SUMS")
    require({path.name for path in folder.iterdir()} == expected, "unexpected release file set")
    for name in expected:
        path = folder / name
        require(path.is_file() and not path.is_symlink(), f"expected a regular file at {path}")
    files = {name: (folder / name).read_bytes() for name in (*hosts, client, node)}
    sums = folder / "SHA256SUMS"
    checks = manifest(files)
    if not write:
        require(sums.read_bytes() == checks, "release checksums differ")
    builds = [host_archive(files[name], arch, version, commit) for name, arch in hosts.items()]
    wheel(files[client], version)
    node_package(files[node], version)
    if evidence is not None:
        check_evidence(evidence, builds)
    if write:
        with sums.open("xb") as stream:
            stream.write(checks)
    return builds


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path, help="directory containing only the release assets")
    parser.add_argument("--write-checksums", action="store_true", help="create a new SHA256SUMS")
    parser.add_argument(
        "--evidence",
        type=Path,
        help="also verify {aarch64,x86_64}-{replace,snapshot}.jsonl against the binaries",
    )
    args = parser.parse_args()
    if output("git", "status", "--porcelain"):
        parser.error("use a clean checkout and an ignored or external release directory")
    version = tomllib.loads((ROOT / "Cargo.toml").read_text())["package"]["version"]
    try:
        builds = verify(
            args.folder,
            version,
            output("git", "rev-parse", "HEAD"),
            args.write_checksums,
            args.evidence,
        )
    except (KeyError, ValueError, OSError, tarfile.TarError, zipfile.BadZipFile) as error:
        parser.error(str(error))
    for release in builds:
        print(release["arch"], release["commit"], release["daemon_sha256"])
    if args.evidence is not None:
        print("Verified both pool policies against each packaged daemon and Guest")
    print(f"Verified both Linux archives, Python wheel and Node package for v{version}")


if __name__ == "__main__":
    main()
