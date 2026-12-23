#!/usr/bin/env python3
"""Install a verified AgentBox host archive. Never start services or modify a ledger."""

import argparse
import fcntl
import hashlib
import json
import os
import platform
import pwd
import re
import stat
import subprocess
import tempfile
from contextlib import contextmanager
from pathlib import Path

BUNDLE = Path(__file__).resolve().parents[1]
CURRENT = Path("usr/local/lib/agentbox/current")
LINKS = {
    "usr/local/bin/agentboxd": "agentboxd",
    "usr/local/lib/agentbox/delegated.py": "deploy/delegated.py",
    "etc/systemd/system/agentbox.service": "deploy/agentbox.service",
    "usr/local/lib/agentbox/guest": "image",
}
FILES = (
    "agentboxd",
    "deploy/agentbox.service",
    "deploy/delegated.py",
    "tools/backup_ledger.py",
    "tools/check_ledger.py",
    "deploy/agentbox.rules.yml",
    "release.json",
    "LICENSE",
    "third_party/musl/COPYRIGHT",
)


def require(ok, message):
    if not ok:
        raise ValueError(message)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def read_file(path):
    require(stat.S_ISREG(path.lstat().st_mode), f"expected a regular file at {path}")
    return path.read_bytes()


def payload(bundle, image):
    entries = {}
    for line in read_file(bundle / "SHA256SUMS").decode().splitlines():
        expected, sep, name = line.partition("  ")
        require(
            sep
            and name
            and not Path(name).is_absolute()
            and ".." not in Path(name).parts
            and name not in entries,
            "malformed package manifest",
        )
        entries[name] = expected
    files = {}
    for name in (*FILES, *(n for n in entries if n.startswith("licenses/"))):
        data = read_file(bundle / name)
        require(digest(data) == entries.get(name), f"package checksum mismatch for {name}")
        files[name] = data
    release = json.loads(files["release.json"])
    require(
        re.fullmatch(r"[0-9]+[.][0-9]+[.][0-9]+", release["version"])
        and re.fullmatch("[0-9a-f]{40}", release["commit"])
        and release["arch"] in ("x86_64", "aarch64"),
        "invalid release identity",
    )
    require(digest(files["agentboxd"]) == release["daemon_sha256"], "incorrect daemon")
    for name in ("kernel", "initrd.gz", "digest"):
        files[f"image/{name}"] = read_file(image / name)
    parts = ":".join(digest(files[f"image/{key}"]) for key in ("kernel", "initrd.gz"))
    identity = "sha256:" + digest(parts.encode())
    require(
        identity == release["image_digest"] == files["image/digest"].decode().strip(),
        "guest does not match this release",
    )
    files["guest.env"] = f"AGENTBOX_IMAGE_DIGEST={identity}\n".encode()
    return release, files


def check_host(arch):
    require(
        os.geteuid() == 0 and platform.system() == "Linux" and platform.machine() == arch,
        "expected root on a matching Linux host",
    )
    service = pwd.getpwnam("agentbox")
    require(
        service.pw_uid != 0 and service.pw_shell.endswith(("/nologin", "/false")),
        "expected a dedicated, non-login agentbox service account",
    )
    state = subprocess.check_output(
        ["/usr/bin/systemctl", "show", "--property=ActiveState", "--value", "agentbox.service"],
        text=True,
    ).strip()
    require(state in ("inactive", "failed"), "drain inventory and stop agentbox.service first")


def directory(root, path, verify):
    current = root
    for name in path.parts:
        current = current / name
        if not verify and not current.is_symlink():
            current.mkdir(exist_ok=True, mode=0o755)
        meta = current.lstat()
        require(
            stat.S_ISDIR(meta.st_mode)
            and meta.st_uid == os.geteuid()
            and meta.st_mode & 0o022 == 0,
            f"unmanaged directory {current}",
        )
    return current


def write_release(folder, files):
    with tempfile.TemporaryDirectory(dir=folder.parent) as temp:
        staging = Path(temp) / "release"
        staging.mkdir(mode=0o755)
        for name, data in files.items():
            path = staging / name
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("xb") as output:
                output.write(data)
                os.fchmod(output.fileno(), 0o755 if name == "agentboxd" else 0o644)
                output.flush()
                os.fsync(output.fileno())
        os.rename(staging, folder)


def check_release(folder, files):
    require(stat.S_ISDIR(folder.lstat().st_mode), "invalid release directory")
    for name, data in files.items():
        path = folder / name
        directory(folder, Path(name).parent, True)
        meta = path.lstat()
        mode = 0o755 if name == "agentboxd" else 0o644
        require(
            meta.st_uid == os.geteuid()
            and stat.S_IMODE(meta.st_mode) == mode
            and read_file(path) == data,
            f"installed file differs from package at {path}",
        )


@contextmanager
def lock_directory(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield fd
    finally:
        os.close(fd)


def deploy(root, release, files, *, switch=False, verify=False):
    release_id = f"{release['version']}-{release['arch']}-{release['commit'][:12]}"
    managed = directory(root, CURRENT.parent, verify)
    destination = directory(root, CURRENT.parent / "releases", verify) / release_id
    current = root / CURRENT
    pointer = f"releases/{release_id}"
    # Serialise installers on the directory inode. A check never changes the installation.
    with lock_directory(managed) as lock:
        if current.is_symlink():
            active = os.readlink(current)
            require(
                re.fullmatch(
                    r"releases/[0-9]+[.][0-9]+[.][0-9]+-(aarch64|x86_64)-[a-f0-9]{12}", active
                ),
                "unmanaged current link",
            )
            require(
                active == pointer or (switch and not verify),
                "release differs, check the backup before --switch",
            )
        else:
            require(not verify and not current.exists(), "missing or unmanaged current link")
        links = {}
        for name, target in LINKS.items():
            path = root / name
            directory(root, Path(name).parent, verify)
            value = os.path.relpath(current / target, path.parent)
            if path.is_symlink():
                require(os.readlink(path) == value, f"unmanaged link at {path}")
            else:
                require(not verify and not path.exists(), f"missing or unmanaged path at {path}")
                links[path] = value
        settings = directory(root, Path("etc/agentbox"), verify) / "host.env"
        if settings.is_symlink() or settings.exists():
            meta = settings.lstat()
            require(
                stat.S_ISREG(meta.st_mode)
                and meta.st_uid == os.geteuid()
                and meta.st_mode & 0o022 == 0,
                "expected an operator-controlled host.env",
            )
        else:
            require(not verify, "missing host.env")
        if not verify and not destination.exists() and not destination.is_symlink():
            write_release(destination, files)
        directory(root, destination.relative_to(root), True)
        check_release(destination, files)
        if not verify:
            if not settings.exists():
                settings.touch(mode=0o600, exist_ok=False)
            for path, value in links.items():
                path.symlink_to(value)
            if not current.is_symlink() or os.readlink(current) != pointer:
                with tempfile.TemporaryDirectory(dir=managed) as temp:
                    link = Path(temp) / "current"
                    link.symlink_to(pointer)
                    os.replace(link, current)
            os.fsync(lock)
    return release_id


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--root",
        type=Path,
        default=Path("/"),
        help="existing staging root, default / for a real installation",
    )
    parser.add_argument("--image-dir", type=Path, required=True)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--switch", action="store_true", help="activate another release on a drained, stopped host"
    )
    mode.add_argument(
        "--verify", action="store_true", help="read-only check of current installed files and links"
    )
    args = parser.parse_args()
    os.umask(0o022)
    try:
        root = args.root.resolve(strict=True)
        release, files = payload(BUNDLE, args.image_dir)
        if root == Path("/") and not args.verify:
            check_host(release["arch"])
        result = deploy(root, release, files, switch=args.switch, verify=args.verify)
    except (KeyError, OSError, ValueError, subprocess.CalledProcessError) as exc:
        parser.error(str(exc))
    print(json.dumps({"release": result, "verified": True}, sort_keys=True))


if __name__ == "__main__":
    main()
