#!/usr/bin/env python3
"""Build a diskless Linux guest without executing package scripts or needing root."""

import argparse
import gzip
import hashlib
import io
import json
import os
import platform
import stat
import struct
import subprocess
import tarfile
import tempfile
import zlib
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parents[1]
GUEST = ROOT / "guest"


def digest(data):
    return hashlib.sha256(data).hexdigest()


def fetch(cache, release, arch, name, checksum, offline=False, repository="main"):
    url = f"https://dl-cdn.alpinelinux.org/alpine/{release}/{repository}/{arch}/{name}"
    return download(cache, url, name, checksum, offline)


def download(cache, url, name, checksum, offline):
    cache.mkdir(parents=True, exist_ok=True)
    target = cache / name
    if not target.exists():
        if offline:
            raise SystemExit(f"Missing cached package {target}")
        with tempfile.NamedTemporaryFile(dir=cache) as tmp:
            subprocess.run(
                [
                    "curl",
                    "-fsSL",
                    "--proto",
                    "=https",
                    "--retry",
                    "3",
                    "--max-time",
                    "180",
                    "-o",
                    tmp.name,
                    url,
                ],
                check=True,
            )
            data = tmp.read()
            if digest(data) != checksum:
                raise SystemExit(f"Unexpected package digest for {name}")
            target.write_bytes(data)
    data = target.read_bytes()
    if digest(data) != checksum:
        raise SystemExit(f"Cache verification failed for {target}")
    return data


class Archive:
    """Assemble newc entries in memory. Symlinks are never followed on the host."""

    def __init__(self):
        self.entries = {}

    def add(self, path, data=b"", mode=stat.S_IFREG | 0o644):
        name = PurePosixPath(path)
        if name.is_absolute() or ".." in name.parts or not name.parts:
            raise ValueError(f"invalid archive name {path}")
        for parent in name.parents:
            if parent.parts:
                self.entries.setdefault(str(parent), (stat.S_IFDIR | 0o755, b""))
        self.entries[str(name)] = (mode, data)

    def symlink(self, path, dest):
        self.add(path, dest.encode(), stat.S_IFLNK | 0o777)

    def add_apk(self, data, include):
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as archive:
            for item in archive:
                if not include(item.name):
                    continue
                if item.issym():
                    self.symlink(item.name, item.linkname)
                elif item.isfile() or item.islnk():
                    self.add(
                        item.name,
                        archive.extractfile(item).read(),
                        stat.S_IFREG | (item.mode & 0o755),
                    )

    def pack(self):
        output = io.BytesIO()
        items = sorted(self.entries.items()) + [("TRAILER!!!", (0, b""))]
        for ino, (name, (mode, data)) in enumerate(items, 1):
            name = name.encode() + b"\0"
            fields = (ino, mode, 0, 0, 1, 0, len(data), 0, 0, 0, 0, len(name), 0)
            output.write(b"070701" + b"".join(f"{n:08x}".encode() for n in fields))
            for part in (name, data):
                output.write(part)
                output.write(bytes(-output.tell() % 4))
        compressed = io.BytesIO()
        with gzip.GzipFile(fileobj=compressed, mode="wb", mtime=0, compresslevel=6) as gz:
            gz.write(output.getvalue())
        return compressed.getvalue()


def kernel_image(apk, arch):
    with tarfile.open(fileobj=io.BytesIO(apk), mode="r:gz") as archive:
        image = archive.extractfile("boot/vmlinuz-virt").read()
    if arch == "aarch64":
        # Linux EFI zboot embeds the raw arm64 Image as a compressed payload.
        if image[4:8] == b"zimg" and image[24:28] == b"gzip":
            offset, length = struct.unpack_from("<II", image, 8)
            image = zlib.decompress(image[offset : offset + length], 31)
        if image[56:60] != b"ARM\x64":
            raise ValueError("unsupported ARM kernel")
    elif image[514:518] != b"HdrS":
        raise ValueError("invalid x86 bzImage")
    return image


def base_guest(arch, cache, offline=False):
    lock = json.loads((GUEST / "packages.lock.json").read_text())
    fs = Archive()
    for pkg, checksum in lock[arch].items():
        data = fetch(cache, lock["release"], arch, pkg, checksum, offline)
        if pkg.startswith("linux-virt-"):
            kernel = kernel_image(data, arch)
            continue
        fs.add_apk(
            data,
            lambda path: (
                path.startswith(
                    ("lib/", "usr/lib/", "usr/bin/python", "bin/busybox", "etc/terminfo/")
                )
                and "__pycache__" not in path
                and not path.endswith((".a", ".pyc"))
            ),
        )
    for directory in ["dev", "sys", "proc", "run", "tmp", "workspace"]:
        fs.add(directory, mode=stat.S_IFDIR | 0o755)
    for applet in (
        "ash sh cat chmod cp date dd echo env false grep head id kill ln ls "
        "mkdir mv od printf ps pwd rm sed sha256sum sleep sort stat tail tar "
        "test touch tr true uname wc whoami yes mount chown base64 find cut readlink "
        "tail dirname basename realpath mktemp rmdir diff cmp awk xargs du df free setsid"
    ).split():
        fs.symlink("bin/" + applet, "busybox")
    # DeerFlow's virtual paths stay inside this VM. Targets appear only
    # when the private session creates them on the per-lease workspace.
    fs.symlink("mnt/user-data", "/workspace/user-data")
    fs.symlink("mnt/skills", "/workspace/skills")
    fs.add(
        "etc/passwd",
        b"root:x:0:0:root:/root:/bin/sh\nagent:x:65534:65534:agent:/workspace:/bin/sh\n",
    )
    fs.add("etc/group", b"root:x:0:\nagent:x:65534:\n")
    return fs, kernel


def install_runtime(fs, arch, cache, role, offline):
    runtime = {"container": "runc", "gvisor": "runsc"}[role]
    meta = json.loads((GUEST / "runtimes.lock.json").read_text())[runtime]
    name, checksum = meta[arch]
    url = f"https://github.com/{meta['project']}/releases/download/{meta['tag']}/{name}"
    data = download(cache / "oci", url, name, checksum, offline)
    mode = stat.S_IFREG | 0o755
    if runtime == "runc":
        fs.add("runtime/runc", data, mode)
    else:
        # Point releases carry the sentry and helpers alongside runsc.
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:bz2") as bundle:
            for item in bundle:
                if item.name == "containerd-shim-runsc-v1" or (
                    item.isdir() and item.name == "gvisor-bin"
                ):
                    continue
                if not item.isfile() or not (
                    item.name == "runsc" or item.name.startswith("gvisor-bin/")
                ):
                    raise ValueError("unexpected runsc package entry")
                fs.add("runtime/" + item.name, bundle.extractfile(item).read(), mode)
        if "runtime/runsc" not in fs.entries:
            raise ValueError("missing runsc")
    fs.add("agentbox/isolated.py", (GUEST / "isolated.py").read_bytes())
    fs.add("agentbox/oci_task.py", (GUEST / "oci_task.py").read_bytes())
    fs.add("agentbox/profile", (role + "\n").encode())


def install_profile(fs, arch, cache, role, offline):
    """Add only pinned distribution files to a separate operator-selected image."""
    lock = json.loads((GUEST / "profiles.lock.json").read_text())
    for group in ("common", role):
        for item, sha256 in lock[arch][group].items():
            repo, name = item.split("/")
            if repo not in ("main", "community") or not name.endswith(".apk"):
                raise ValueError("invalid profile dependency")
            data = fetch(cache, lock["release"], arch, name, sha256, offline, repo)
            fs.add_apk(
                data,
                lambda path: (
                    path.startswith(
                        (
                            "lib/",
                            "usr/lib/",
                            "usr/bin/",
                            "usr/share/",
                            "etc/fonts/",
                            "etc/X11/",
                            "etc/xdg/",
                        )
                    )
                    and not path.startswith(("usr/share/doc/", "usr/share/man/"))
                    and path not in fs.entries
                ),
            )
    if role == "desktop":
        fs.add("agentbox/desktop.py", (GUEST / "desktop.py").read_bytes())
    fs.add("agentbox/profile", (role + "\n").encode())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--arch",
        choices=["aarch64", "x86_64"],
        default={"arm64": "aarch64"}.get(platform.machine(), platform.machine()),
    )
    parser.add_argument("--output", type=Path)
    parser.add_argument("--cache", type=Path, default=ROOT / ".build/downloads")
    parser.add_argument("--offline", action="store_true")
    parser.add_argument(
        "--profile",
        choices=["browser", "desktop", "container", "gvisor"],
        help="extra tools for a dedicated private guest",
    )
    parser.add_argument(
        "--oci-layout", type=Path, help="offline, operator-approved OCI application"
    )
    parser.add_argument("--oci-manifest", help="pin the platform manifest by sha256 digest")
    args = parser.parse_args()
    if (args.oci_layout is None) != (args.oci_manifest is None):
        parser.error("--oci-layout and --oci-manifest must be provided together")
    if args.oci_layout and not args.output:
        parser.error("use a separate --output directory for an application image")
    if args.profile and (not args.output or args.oci_layout):
        parser.error("--profile requires a separate --output and no --oci-layout")
    out = args.output or ROOT / ".build" / args.arch
    out.mkdir(parents=True, exist_ok=True)
    fs, kernel = base_guest(args.arch, args.cache / args.arch, args.offline)
    if args.profile in {"container", "gvisor"}:
        install_runtime(fs, args.arch, args.cache, args.profile, args.offline)
    elif args.profile:
        install_profile(fs, args.arch, args.cache / args.arch, args.profile, args.offline)
    if args.profile in {"container", "gvisor"}:
        fs.add("init", (GUEST / "runtime-init").read_bytes(), stat.S_IFREG | 0o755)
        fs.add("agentbox/start", (GUEST / "init").read_bytes(), stat.S_IFREG | 0o755)
    else:
        fs.add("init", (GUEST / "init").read_bytes(), stat.S_IFREG | 0o755)
    fs.add("agentbox/guest.py", (GUEST / "guest.py").read_bytes())
    fs.add("agentbox/bridge.py", (GUEST / "bridge.py").read_bytes())
    fs.add("agentbox/files.py", (GUEST / "files.py").read_bytes())
    fs.add("agentbox/tree.py", (ROOT / "sdk/python/agentbox/tree.py").read_bytes())
    fs.add("agentbox/agentbox_guest.py", (GUEST / "agentbox_guest.py").read_bytes())
    if args.oci_layout:
        import sys

        sys.path.insert(0, str(ROOT / "tools"))
        from oci_layout import install

        install(fs, args.oci_layout, args.oci_manifest, args.arch)
    initrd = fs.pack()
    image_id = "sha256:" + digest((digest(kernel) + ":" + digest(initrd)).encode())
    artifacts = {"kernel": kernel, "initrd.gz": initrd, "digest": (image_id + "\n").encode()}
    for name, data in artifacts.items():
        with tempfile.NamedTemporaryFile(dir=out, delete=False) as tmp:
            tmp.write(data)
        os.replace(tmp.name, out / name)
    print(image_id)


if __name__ == "__main__":
    main()
