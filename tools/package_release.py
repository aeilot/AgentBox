#!/usr/bin/env python3
"""Build a versioned Linux host archive from a clean, locked checkout."""

import argparse
import gzip
import hashlib
import io
import json
import os
import shlex
import subprocess
import tarfile
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
# Explicit distribution contents. Do not package local images, ledgers, keys or build caches.
PAYLOAD = (
    "LICENSE",
    "SECURITY.md",
    "deploy/INSTALL.md",
    "deploy/agentbox.service",
    "deploy/agentbox.sysusers.conf",
    "deploy/agentbox.rules.yml",
    "deploy/delegated.py",
    "deploy/install.py",
    "guest/init",
    "guest/runtime-init",
    "guest/agentbox_guest.py",
    "guest/guest.py",
    "guest/bridge.py",
    "guest/desktop.py",
    "guest/isolated.py",
    "guest/oci_task.py",
    "guest/runtimes.lock.json",
    "guest/files.py",
    "guest/packages.lock.json",
    "guest/profiles.lock.json",
    "guest/profiles.digests.json",
    "guest/digests.json",
    "sdk/python/agentbox/tree.py",
    "tools/backup_ledger.py",
    "tools/build_guest.py",
    "tools/fetch_oci.py",
    "tools/oci_layout.py",
    "tools/check_ledger.py",
    "third_party/musl/COPYRIGHT",
)


def output(*args):
    return subprocess.check_output(args, cwd=ROOT, text=True).strip()


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def build_environment():
    # Panic locations can contain absolute dependency and toolchain paths
    # even in a stripped binary. Use logical roots in distributed artifacts.
    env = os.environ.copy()
    flags = env.get("CARGO_ENCODED_RUSTFLAGS")
    args = flags.split("\x1f") if flags else shlex.split(env.get("RUSTFLAGS", ""))
    for source, dest in (
        (Path.home(), "/build/home"),
        (Path(env.get("CARGO_HOME", Path.home() / ".cargo")), "/build/cargo"),
        (Path(output("rustc", "--print", "sysroot")), "/build/rust"),
        (ROOT, "/build/agentbox"),
    ):
        args.append(f"--remap-path-prefix={source.resolve()}={dest}")
    env["CARGO_ENCODED_RUSTFLAGS"] = "\x1f".join(args)
    return env


def encode(value):
    return (json.dumps(value, sort_keys=True, indent=2) + "\n").encode()


def dependencies(target, files):
    lock = tomllib.loads((ROOT / "Cargo.lock").read_text())
    hashes = {(p["name"], p["version"]): p["checksum"] for p in lock["package"] if "checksum" in p}
    metadata = json.loads(
        output(
            "cargo",
            "metadata",
            "--locked",
            "--offline",
            "--filter-platform",
            target,
            "--format-version",
            "1",
        )
    )
    records = []
    for item in metadata["packages"]:
        if item["id"] == metadata["resolve"]["root"]:
            continue
        name, version = item["name"], item["version"]
        folder = Path(item["manifest_path"]).parent
        notices = []
        for path in sorted(folder.iterdir()):
            if path.name.lower().startswith(
                ("license", "notice", "copyright", "copying", "unlicense")
            ):
                if not path.is_file() or path.is_symlink():
                    raise ValueError(f"inspect non-file license material in {name}")
                dest = f"licenses/crates/{name}-{version}/{path.name}"
                files[dest] = path.read_bytes()
                notices.append(dest)
        if not notices or not item["license"]:
            raise ValueError(f"missing license information for {name}")
        records.append(
            {
                "name": name,
                "version": version,
                "sha256": hashes[name, version],
                "license": item["license"],
                "notices": notices,
            }
        )
    files["licenses/cargo.json"] = encode({"target": target, "packages": records})
    sysroot = Path(output("rustc", "--print", "sysroot"))
    libc = sysroot / "lib/rustlib" / target / "lib/self-contained/libc.a"
    if b"1.2.5\x00" not in libc.read_bytes():
        raise ValueError("update musl distribution notices before changing the libc version")
    docs = sysroot / "share/doc/rust"
    files["licenses/rust/COPYRIGHT-library.html"] = (docs / "COPYRIGHT-library.html").read_bytes()
    for path in sorted((docs / "licenses").glob("*.txt")):
        files["licenses/rust/" + path.name] = path.read_bytes()
    return Path(metadata["target_directory"]) / target / "release" / "agentboxd"


def manifest(files):
    return "".join(
        f"{sha256(content)}  {path}\n" for path, content in sorted(files.items())
    ).encode()


def archive(files, dest, name, epoch):
    files["SHA256SUMS"] = manifest(files)
    dest.mkdir(parents=True, exist_ok=True)
    result = dest / f"{name}.tar.gz"
    with (
        result.open("wb") as stream,
        gzip.GzipFile(filename="", mode="wb", fileobj=stream, mtime=epoch) as zipped,
        tarfile.open(fileobj=zipped, mode="w|", format=tarfile.PAX_FORMAT) as tar,
    ):
        for path, content in sorted(files.items()):
            member = tarfile.TarInfo(f"{name}/{path}")
            member.size = len(content)
            member.mode = 0o755 if path == "agentboxd" else 0o644
            member.mtime = epoch
            tar.addfile(member, io.BytesIO(content))
    print(f"{sha256(result.read_bytes())}  {result.name}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--arch", choices=("x86_64", "aarch64"), required=True)
    parser.add_argument("--out", type=Path, default=ROOT / ".build/dist")
    args = parser.parse_args()
    if output("git", "status", "--porcelain", "--untracked-files=normal"):
        parser.error("commit the source and use an ignored or external output directory")
    commit = output("git", "rev-parse", "HEAD")
    epoch = int(output("git", "show", "-s", "--format=%ct", commit))
    version = tomllib.loads((ROOT / "Cargo.toml").read_text())["package"]["version"]
    name = f"agentbox-{version}-linux-{args.arch}"
    target = f"{args.arch}-unknown-linux-musl"
    subprocess.run(
        ["cargo", "build", "--locked", "--release", "--target", target, "--bin", "agentboxd"],
        cwd=ROOT,
        env=build_environment(),
        check=True,
    )
    files = {path: (ROOT / path).read_bytes() for path in PAYLOAD}
    binary = dependencies(target, files)
    files["agentboxd"] = binary.read_bytes()
    for private_path in (Path.home(), ROOT):
        if os.fsencode(private_path.resolve()) + b"/" in files["agentboxd"]:
            parser.error("absolute path from the build host remains in the executable")
    info = output("file", "-b", str(binary))
    cpu = {"aarch64": "aarch64", "x86_64": "x86-64"}[args.arch]
    if "ELF 64-bit" not in info or "static" not in info or cpu not in info:
        parser.error(f"expected static {args.arch} Linux executable, found {info}")
    files["release.json"] = encode(
        {
            "version": version,
            "commit": commit,
            "arch": args.arch,
            "target": target,
            "rustc": output("rustc", "--version"),
            "daemon_sha256": sha256(files["agentboxd"]),
            "image_digest": json.loads(files["guest/digests.json"])[args.arch],
        }
    )
    archive(files, args.out, name, epoch)


if __name__ == "__main__":
    main()
