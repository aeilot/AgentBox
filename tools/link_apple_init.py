#!/usr/bin/env python3
"""Link the Rust musl guest with its static PIE startup objects."""

import os
import sys
from pathlib import Path

STARTUP = {"crt1.o": "rcrt1.o", "crtbegin.o": "crtbeginS.o", "crtend.o": "crtendS.o"}


def arguments(args):
    args = list(args)
    if args[:2] == ["-flavor", "gnu"]:
        args = args[2:]
    found = set()
    if "-static" not in args:
        raise ValueError("expected static musl linking")
    for i, arg in enumerate(args):
        p = Path(arg)
        if p.name in STARTUP and p.parent.name == "self-contained":
            if p.name in found or "aarch64-unknown-linux-musl" not in p.parts:
                raise ValueError("ambiguous target or startup object")
            found.add(p.name)
            args[i] = str(p.with_name(STARTUP[p.name]))
    if found != set(STARTUP):
        raise ValueError("unrecognized Rust musl startup objects")
    return [*args, "-pie", "--no-dynamic-linker", "-z", "noexecstack", "-z", "relro", "-z", "now"]


if __name__ == "__main__":
    os.execv(os.environ["AGENTBOX_LD_LLD"], ["ld.lld", *arguments(sys.argv[1:])])
