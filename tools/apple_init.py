"""Build the optional Apple guest supervisor and check its executable format."""

import os
import shutil
import struct
import subprocess
from pathlib import Path

from build_guest import GUEST, ROOT

TARGET = "aarch64-unknown-linux-musl"
PREFIX = "CARGO_TARGET_AARCH64_UNKNOWN_LINUX_MUSL_"
LINKER = Path(__file__).resolve().with_name("link_apple_init.py")
HEADER = struct.Struct("<16sHHIQQQIHHHHHH")
SEGMENT = struct.Struct("<IIQQQQQQ")
LOAD, DYNAMIC, INTERP = 1, 2, 3
STACK, RELRO = 0x6474E551, 0x6474E552


def validate_init(data):
    if not HEADER.size <= len(data) <= 4 << 20:
        raise ValueError("unexpected init size")
    identity, kind, arch, version, entry, offset, _, _, size, stride, count, *_ = (
        HEADER.unpack_from(data)
    )
    if (
        identity[:7] != b"\x7fELF\x02\x01\x01"
        or (kind, arch, version) != (3, 183, 1)
        or size != HEADER.size
        or stride != SEGMENT.size
        or not 1 <= count <= 128
        or offset + count * stride > len(data)
    ):
        raise ValueError("expected arm64 PIE")
    executable = stack = relro = False
    for i in range(count):
        tag, flags, start, base, _, length, memory, _ = SEGMENT.unpack_from(
            data, offset + i * stride
        )
        if start + length > len(data) or tag == INTERP:
            raise ValueError("unexpected interpreter or truncated segment")
        if tag == LOAD:
            if flags & 3 == 3 or length > memory:
                raise ValueError("unsafe mapping")
            if flags & 1 and base <= entry < base + length:
                executable = True
        elif tag == STACK:
            if flags & 1:
                raise ValueError("executable stack")
            stack = True
        elif tag == RELRO:
            relro = memory > 0
        elif tag == DYNAMIC:
            if length % 16 or any(
                key in (1, 22) for key, _ in struct.iter_unpack("<QQ", data[start : start + length])
            ):
                raise ValueError("external dependency or text relocation")
    if not (executable and stack and relro):
        raise ValueError("missing executable entry, GNU stack or RELRO")


def build(offline):
    lld = shutil.which("ld.lld")
    if not lld:
        raise ValueError("install LLVM lld for the native guest")
    output = ROOT / ".build" / "apple-init"
    env = os.environ.copy()
    env.update(
        {
            "AGENTBOX_LD_LLD": str(Path(lld).resolve()),
            PREFIX + "LINKER": str(LINKER),
            PREFIX + "RUSTFLAGS": (
                "-C linker-flavor=ld.lld -C relocation-model=pic -C target-feature=+crt-static "
                "-C force-frame-pointers=yes -C relro-level=full"
            ),
        }
    )
    subprocess.run(
        [
            "cargo",
            "build",
            "--release",
            "--locked",
            *(["--offline"] if offline else []),
            "--target",
            TARGET,
            "--target-dir",
            output,
            "--manifest-path",
            GUEST / "apple-init/Cargo.toml",
        ],
        env=env,
        check=True,
    )
    data = (output / TARGET / "release/agentbox-apple-init").read_bytes()
    validate_init(data)
    return data
