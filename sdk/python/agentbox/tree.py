"""Bounded, deterministic file trees shared by the client and unprivileged guest.

The format has no links, devices, owner IDs, compression or absolute paths.
All path components from a peer are validated before touching the destination.
"""

import ctypes
import errno
import hashlib
import os
import shutil
import stat
import struct
import sys
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

MAX_BYTES = 16 << 20
MAX_FILE = 8 << 20
MAX_ENTRIES = 2048
MAX_DEPTH = 48
MAX_PATH = 2048
MAGIC = b"ABXT\x01"
HEADER = struct.Struct("!HBI")
DIGEST = 32
DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
DIRECTORY, FILE, EXECUTABLE = range(3)


def check(ok):
    if not ok:
        raise ValueError("invalid or oversized file tree")


def components(name):
    parts = name.split("/")
    check(len(parts) <= MAX_DEPTH and len(name.encode()) <= MAX_PATH)
    for part in parts:
        check(part not in {"", ".", ".."} and len(part.encode()) <= 255)
        check("\0" not in part and "\\" not in part)
    return tuple(parts)


@contextmanager
def descend(parent, parts):
    fd = os.dup(parent)
    try:
        for part in parts:
            child = os.open(part, DIR, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


@contextmanager
def location(path, guest):
    """The SDK selects the local parent. A guest path always starts at /workspace."""
    if guest:
        check(isinstance(path, str) and path.startswith("/workspace/"))
        parts = components(path[len("/workspace/") :])
        base = os.open("/workspace", DIR)
    else:
        local = Path(path)
        parts = components(local.name)
        base = os.open(local.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        with descend(base, parts[:-1]) as parent:
            yield parent, parts[-1]
    finally:
        os.close(base)


def pack(path, *, guest=False, root=None):
    data = bytearray(MAGIC)
    count = 0

    def visit(parent, name, relative):
        nonlocal count
        count += 1
        check(count <= MAX_ENTRIES)
        components(relative)
        key = relative.encode()
        before = os.stat(name, dir_fd=parent, follow_symlinks=False)
        directory = stat.S_ISDIR(before.st_mode)
        check(directory or (stat.S_ISREG(before.st_mode) and before.st_nlink == 1))
        flags = DIR if directory else os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
        fd = os.open(name, flags, dir_fd=parent)
        try:
            info = os.fstat(fd)
            check(os.path.samestat(info, before))
            size = 0 if directory else info.st_size
            check(
                size <= MAX_FILE and len(data) + HEADER.size + len(key) + size + DIGEST <= MAX_BYTES
            )
            kind = DIRECTORY if directory else (EXECUTABLE if info.st_mode & 0o100 else FILE)
            data.extend(HEADER.pack(len(key), kind, size))
            data.extend(key)
            if directory:
                names = []
                with os.scandir(fd) as entries:
                    for entry in entries:
                        check(len(names) + count < MAX_ENTRIES)
                        names.append(entry.name)
                for child in sorted(names):
                    visit(fd, child, relative + "/" + child)
            else:
                remaining = size
                while remaining:
                    chunk = os.read(fd, min(65536, remaining))
                    check(chunk)
                    data.extend(chunk)
                    remaining -= len(chunk)
                check(not os.read(fd, 1))
            after = os.fstat(fd)
            check(info.st_ctime_ns == after.st_ctime_ns and info.st_mtime_ns == after.st_mtime_ns)
        finally:
            os.close(fd)

    with location(path, guest) as (parent, name):
        if root is not None:
            check(not guest and len(components(root)) == 1)
        visit(parent, name, name if root is None else root)
    data.extend(hashlib.sha256(data).digest())
    return bytes(data)


def entries(blob):
    """Return validated (components, kind, payload) records with one common root."""
    check(len(MAGIC) + DIGEST < len(blob) <= MAX_BYTES and blob.startswith(MAGIC))
    data = memoryview(blob)[:-DIGEST]
    check(hashlib.sha256(data).digest() == blob[-DIGEST:])
    pos = len(MAGIC)
    records = []
    known = {}
    while pos < len(data):
        check(len(records) < MAX_ENTRIES and pos + HEADER.size <= len(data))
        length, kind, size = HEADER.unpack_from(data, pos)
        pos += HEADER.size
        check(kind in {DIRECTORY, FILE, EXECUTABLE} and (kind != DIRECTORY or size == 0))
        check(size <= MAX_FILE and pos + length + size <= len(data))
        parts = components(bytes(data[pos : pos + length]).decode())
        pos += length
        check(parts not in known)
        if not records:
            check(len(parts) == 1)
        else:
            check(known.get(parts[:-1]) == DIRECTORY)
        known[parts] = kind
        records.append((parts, kind, data[pos : pos + size]))
        pos += size
    return records


def rename_new(stage, parent, name):
    """Atomic no-clobber publication. Never downgrade on a syscall error."""
    libc = ctypes.CDLL(None, use_errno=True)
    args = (stage, b"item", parent, os.fsencode(name))
    if sys.platform.startswith("linux") and hasattr(libc, "renameat2"):
        result = libc.renameat2(*args, 1)  # RENAME_NOREPLACE
    elif sys.platform.startswith("linux") and os.uname().machine in {"x86_64", "aarch64"}:
        # The pinned musl 1.2.5 guest has no libc wrapper for renameat2.
        nr = {"aarch64": 276, "x86_64": 316}[os.uname().machine]
        result = libc.syscall(nr, *args, 1)
    elif sys.platform == "darwin":
        result = libc.renameatx_np(*args, 4)  # RENAME_EXCL
    else:
        raise OSError(errno.ENOTSUP, "atomic publication unavailable")
    if result:
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err))


def _single_writer_rename(stage, parent, name):
    # The dedicated gVisor image runs a single foreground task as PID 1.
    # No job, peer, or host mount can modify /workspace concurrently. The
    # supervisor drains the entire command cgroup before starting this task.
    # runsc's gofer rejects RENAME_NOREPLACE, so use one atomic rename
    # under that existing exclusion. lstat sees even a dangling symlink.
    try:
        os.stat(name, dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError:
        os.rename("item", name, src_dir_fd=stage, dst_dir_fd=parent)
        return
    raise FileExistsError(errno.EEXIST, "destination exists")


def _publish(parent, name, records, guest):
    temporary = ".agentbox-" + uuid4().hex
    os.mkdir(temporary, 0o700, dir_fd=parent)
    try:
        with descend(parent, (temporary,)) as staging:
            for parts, kind, payload in records:
                relative = ("item", *parts[1:])
                with descend(staging, relative[:-1]) as folder:
                    leaf = relative[-1]
                    if kind == DIRECTORY:
                        os.mkdir(leaf, 0o700, dir_fd=folder)
                    else:
                        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
                        mode = 0o700 if kind == EXECUTABLE else 0o600
                        fd = os.open(leaf, flags, mode, dir_fd=folder)
                        with os.fdopen(fd, "wb") as stream:
                            stream.write(payload)
                            os.fchmod(stream.fileno(), mode)
            if (
                guest
                and __name__ == "__main__"
                and os.getpid() == 1
                and os.path.isfile("/agentbox/single-writer")
            ):
                _single_writer_rename(staging, parent, name)
            else:
                rename_new(staging, parent, name)
    finally:
        shutil.rmtree(temporary, dir_fd=parent)


def publish(blob, path, *, guest=False, exact=False):
    records = entries(blob)
    root = records[0][0][0]
    if guest and path == "/workspace" and not exact:
        path = "/workspace/" + root
        exact = True
    with location(path, guest) as (parent, name):
        if not exact:
            try:
                existing = os.stat(name, dir_fd=parent, follow_symlinks=False)
            except FileNotFoundError:
                pass
            else:
                if not stat.S_ISDIR(existing.st_mode):
                    raise FileExistsError(errno.EEXIST, "destination exists")
                with descend(parent, (name,)) as folder:
                    _publish(folder, root, records, guest)
                return
        _publish(parent, name, records, guest)


def guest_main():
    # Invoked by direct exec as uid 65534. All incoming data must arrive before
    # the first filesystem mutation. The enclosing request pins the input hash.
    op, path = sys.argv[1:3]
    if op == "pack":
        sys.stdout.buffer.write(pack(path, guest=True))
    elif op in {"put", "checkout"}:
        data = sys.stdin.buffer.read(MAX_BYTES + 1)
        check(hashlib.sha256(data).hexdigest() == sys.argv[3])
        publish(data, path, guest=True, exact=op == "checkout")
    else:
        raise ValueError("unknown operation")


if __name__ == "__main__":
    try:
        guest_main()
    except FileExistsError:
        sys.exit(3)
    except FileNotFoundError:
        sys.exit(4)
    except PermissionError:
        sys.exit(6)
    except OSError as exc:
        sys.exit(5 if exc.errno in (errno.ENOSPC, errno.EDQUOT) else 2)
    except (ValueError, IndexError):
        sys.exit(2)
