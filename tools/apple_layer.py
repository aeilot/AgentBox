"""Build the pinned read-only library layer for Apple Silicon guests."""

import io
import json
import stat
import tarfile
import tempfile
from pathlib import Path

from apple_builder import RECIPE, bootstrap, read_outputs, run_builder, tools_archive
from build_guest import GUEST

# PID 1, process management, encodings, paths, JSON and common SDK imports.
# This affects placement only. All installed files retain their contents.
CORE = frozenset(
    """
    _collections_abc _weakrefset abc base64 codecs collections contextlib copyreg ctypes
    encodings enum fnmatch functools genericpath hashlib importlib io ipaddress json keyword
    locale operator os pathlib platform posixpath re reprlib selectors signal site stat
    struct subprocess threading types urllib uuid warnings weakref zipimport
    """.split()
)


def hot_file(path, *, compact=False):
    if path.startswith("usr/bin/"):
        return True
    if path.startswith("usr/lib/python3.12/"):
        # Compact images trust sealed bytecode. Only tracebacks and modules
        # without a cache still read these sources.
        if compact and path.endswith(".py"):
            return False
        relative = path.removeprefix("usr/lib/python3.12/").removeprefix("__pycache__/")
        # Native PID 1 doesn't import Python packages during boot. Keep
        # startup codecs and common entry points hot. The rest still ship
        # byte-for-byte on the authenticated read-only device.
        if compact and relative.startswith(("encodings/", "urllib/", "ctypes/", "importlib/")):
            module = relative.replace("/__pycache__/", "/").split(".", 1)[0]
            return module in {
                "encodings/__init__",
                "encodings/aliases",
                "encodings/ascii",
                "encodings/utf_8",
                "encodings/latin_1",
                "urllib/__init__",
                "urllib/parse",
                "ctypes/__init__",
                "ctypes/_endian",
                "importlib/__init__",
            }
        if relative.startswith("lib-dynload/"):
            return relative.split("/")[1].split(".")[0] in {
                "_blake2",
                "_ctypes",
                "_hashlib",
                "_json",
                "_posixsubprocess",
                "_struct",
                "binascii",
                "fcntl",
                "math",
                "resource",
                "select",
                "termios",
            }
        return relative.split("/")[0].split(".")[0] in CORE
    return path.startswith(
        ("usr/lib/libpython", "usr/lib/libffi.", "usr/lib/libz.", "usr/lib/libcrypto.")
    )


def partition(fs, output, *, compact=False):
    """Move only regular /usr files. Preserve all upstream links and directory modes."""
    with tarfile.open(fileobj=output, mode="w", format=tarfile.GNU_FORMAT) as tar:
        for path, (mode, data) in sorted(fs.entries.items()):
            if (
                not path.startswith("usr/")
                or not stat.S_ISREG(mode)
                or hot_file(path, compact=compact)
            ):
                continue
            relative = path.removeprefix("usr/")
            item = tarfile.TarInfo(relative)
            item.mode = stat.S_IMODE(mode)
            item.size = len(data)
            tar.addfile(item, io.BytesIO(data))
            fs.symlink(path, "/runtime/" + relative)


def build(fs, cache, offline, *, compact=False):
    lock = json.loads((RECIPE / "layer.lock.json").read_text())
    builder = tools_archive(cache, lock, offline)
    builder.symlink("bin/sh", "busybox")
    for name in ("tmp", "dev", "proc", "sys"):
        builder.add(name, mode=stat.S_IFDIR | 0o755)
    if compact:
        builder.add("compact-layer")
    builder.add("init", (RECIPE / "layer-init").read_bytes(), stat.S_IFREG | 0o755)
    kernel = bootstrap(builder, cache, offline)
    with tempfile.TemporaryDirectory() as folder:
        work = Path(folder)
        (work / "bootstrap").write_bytes(kernel)
        (work / "builder.gz").write_bytes(builder.pack(level=1))
        with (work / "source.raw").open("xb") as source:
            partition(fs, source, compact=compact)
        run_builder(work, jobs=2, memory_mib=768, timeout=90)
        image = read_outputs(work, {"runtime.sqfs": 64 << 20})["runtime.sqfs"]
    if image[:4] != b"hsqs" or len(image) % 4096:
        raise ValueError("expected an aligned SquashFS image")
    fs.add("runtime", mode=stat.S_IFDIR | 0o755)
    mode, init = fs.entries["init"]
    marker = b"exec /usr/bin/python3"
    if init.count(marker) != 1:
        raise ValueError("missing PID 1 launch")
    fs.add(
        "init", init.replace(marker, (GUEST / "apple-layer.sh").read_bytes() + b"\n" + marker), mode
    )
    return image
