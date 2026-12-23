"""Unprivileged file operations on a checked-out project.

One foreground command owns this guest. All work happens under the same uid and
lifetime as the tenant, without a privileged filesystem service.
"""

import errno
import json
import os
import shutil
import stat
import sys
import tempfile
from pathlib import Path

ROOT = Path("/workspace/project")
MAX_FILE = 8 << 20
MAX_ENTRIES = 2048


def project_path(name):
    path = Path(name)
    if not path.is_relative_to(ROOT) or ".." in path.parts:
        raise PermissionError(errno.EACCES, "outside project")
    current = ROOT
    if current.is_symlink():
        raise PermissionError(errno.EACCES, "invalid project root")
    for component in path.relative_to(ROOT).parts:
        current /= component
        if current.is_symlink():
            raise PermissionError(errno.EACCES, "unsupported project link")
    return path


def entry(path):
    info = path.lstat()
    is_dir = stat.S_ISDIR(info.st_mode)
    if not is_dir and not stat.S_ISREG(info.st_mode):
        raise OSError(errno.EINVAL, "expected file or directory")
    return dict(
        name=path.name, path=str(path), is_dir=is_dir, size=None if is_dir else info.st_size
    )


def write(path, data):
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
    except FileExistsError as exc:
        raise NotADirectoryError(errno.ENOTDIR, "file used as parent") from exc
    mode = 0o600
    if path.exists():
        if entry(path)["is_dir"]:
            raise IsADirectoryError(errno.EISDIR, "expected file")
        if not os.access(path, os.W_OK):
            raise PermissionError(errno.EACCES, "file is read-only")
        mode |= path.stat().st_mode & 0o100
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(data)
            os.fchmod(stream.fileno(), mode)
        os.replace(temporary, path)
    finally:
        if temporary:
            temporary.unlink(missing_ok=True)


def execute(action, name, *args):
    data = None
    if action == "write":
        data = sys.stdin.buffer.read(MAX_FILE + 1)
        if len(data) != int(args[0]) or len(data) > MAX_FILE:
            raise OSError(errno.EFBIG, "incomplete or oversized file")
    path = project_path(name)
    if action == "write":
        write(path, data)
    elif action == "read":
        item = entry(path)
        if item["size"] is not None and item["size"] > MAX_FILE:
            raise OSError(errno.EFBIG, "file too large")
        sys.stdout.buffer.write(path.read_bytes())
    elif action == "stat":
        print(json.dumps(entry(path)))
    elif action == "list":
        items = []
        for child in path.iterdir():
            if len(items) >= MAX_ENTRIES:
                raise OSError(errno.EFBIG, "directory too large")
            items.append(entry(child))
        print(json.dumps(sorted(items, key=lambda x: x["name"])))
    elif action == "mkdir":
        path.mkdir(parents=True, exist_ok=True)
    elif action == "remove":
        if path == ROOT:
            raise PermissionError(errno.EACCES, "protected project root")
        if path.is_dir():
            shutil.rmtree(path)
        else:
            path.unlink()
    elif action == "exists":
        print(json.dumps(path.exists()))
    else:
        raise OSError(errno.EINVAL, "unsupported file operation")


if __name__ == "__main__":
    try:
        execute(*sys.argv[1:])
    except OSError as exc:
        # Report fixed Linux errno values only. Never return host or guest paths.
        sys.exit(exc.errno if exc.errno in {1, 2, 13, 17, 20, 21, 22, 27, 28, 36, 39} else 5)
