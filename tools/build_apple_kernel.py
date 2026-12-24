#!/usr/bin/env python3
"""Build a VZ kernel in a disposable offline arm64 VM."""

import argparse
import json
import os
import stat
import tempfile
from pathlib import Path

from apple_builder import RECIPE, bootstrap, read_outputs, run_builder, tools_archive
from build_guest import ROOT, digest, download

SOURCE_URL = "https://cdn.kernel.org/pub/linux/kernel/v6.x/"

# Check the resolved configuration. An olddefconfig dependency can silently
# override a requested flag. The production Linux backend uses its own image.
REQUIRED = """
ARM64_4K_PAGES BLK_DEV_INITRD RD_GZIP DEVTMPFS TMPFS PROC_FS SYSFS UNIX UNIX98_PTYS
VIRTIO_PCI PCI_HOST_GENERIC VIRTIO_CONSOLE HW_RANDOM_VIRTIO
MULTIUSER CGROUPS CGROUP_PIDS CGROUP_DEVICE MEMCG CGROUP_SCHED NAMESPACES
SECURITY SECURITY_YAMA SECURITY_LANDLOCK SECCOMP SECCOMP_FILTER CPU_MITIGATIONS
RANDOMIZE_BASE RANDOMIZE_KSTACK_OFFSET_DEFAULT STRICT_KERNEL_RWX UNMAP_KERNEL_AT_EL0
STACKPROTECTOR_STRONG VMAP_STACK GCC_PLUGIN_LATENT_ENTROPY ARM64_PTR_AUTH_KERNEL
ARM64_BTI INIT_STACK_ALL_ZERO INIT_ON_ALLOC_DEFAULT_ON ZERO_CALL_USED_REGS
FORTIFY_SOURCE HARDENED_USERCOPY_DEFAULT_ON SLAB_FREELIST_RANDOM SLAB_FREELIST_HARDENED
""".split()


LAYER_DRIVERS = ("BLOCK", "VIRTIO_BLK", "SQUASHFS", "SQUASHFS_ZSTD")


def verify_config(data, *, runtime_layer=False):
    active = dict(
        line.split("=", 1) for line in data.decode().splitlines() if line.startswith("CONFIG_")
    )
    for name in [*REQUIRED, *(LAYER_DRIVERS if runtime_layer else ())]:
        if active.get("CONFIG_" + name) != "y":
            raise ValueError(f"missing CONFIG_{name}")
    forbidden = ["MODULES", "DEVMEM", "KEXEC", "COREDUMP", "VIRTUALIZATION"]
    if runtime_layer:
        forbidden.extend(["BLK_DEV_LOOP", "BLK_DEV_RAM", "OVERLAY_FS", "FUSE_FS", "EXT4_FS"])
    else:
        forbidden.append("BLOCK")
    for name in forbidden:
        if "CONFIG_" + name in active:
            raise ValueError(f"unexpected CONFIG_{name}")
    if int(active["CONFIG_ARCH_MMAP_RND_BITS"]) < 28:
        raise ValueError("unexpected mmap randomization")


def build_environment(cache, lock, offline, source_size, *, runtime_layer=False):
    fs = tools_archive(cache, lock, offline)
    for tool in "sh awk hostname which patch mktemp getopt ash hexdump modprobe".split():
        if not any(f"{base}/{tool}" in fs.entries for base in ("usr/bin", "bin")):
            fs.symlink("bin/" + tool, "busybox")
    for name in "tmp run root sys dev proc var src opt".split():
        fs.add(name, mode=stat.S_IFDIR | 0o755)
    fs.add("etc/passwd", b"root:x:0:0:root:/root:/bin/sh\n")
    fs.add("etc/group", b"root:x:0:root\n")
    fs.add("init", (RECIPE / "init").read_bytes(), stat.S_IFREG | 0o755)
    prefix = b"runtime_layer=1\n" if runtime_layer else b""
    fs.add("configure.sh", prefix + (RECIPE / "configure.sh").read_bytes())
    fs.add("source-size", str(source_size).encode())

    kernel = bootstrap(fs, cache, offline)
    return kernel, fs.pack(level=1)


def compile_image(work, jobs, *, runtime_layer=False):
    run_builder(work, jobs, memory_mib=4096, timeout=1800)
    outputs = read_outputs(work, {".config": 1 << 20, "arch/arm64/boot/Image": 60 << 20})
    config = outputs[".config"]
    verify_config(config, runtime_layer=runtime_layer)
    image = outputs["arch/arm64/boot/Image"]
    if image[56:60] != b"ARM\x64":
        raise ValueError("expected a raw arm64 Image")
    return config, image


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cache", type=Path, default=ROOT / ".build/downloads")
    parser.add_argument("--output", type=Path, default=ROOT / ".build/apple-kernel")
    parser.add_argument("--offline", action="store_true")
    parser.add_argument("--runtime-layer", action="store_true", help="allow read-only SquashFS")
    parser.add_argument("--jobs", type=int, default=4, choices=range(1, 9))
    args = parser.parse_args()
    lock = json.loads((RECIPE / "build.lock.json").read_text())
    source = download(
        args.cache / "apple-kernel",
        SOURCE_URL + lock["kernel"],
        lock["kernel"],
        lock["sha256"],
        args.offline,
    )
    args.output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=args.output) as tmp:
        work = Path(tmp)
        with (work / "source.raw").open("xb") as disk:
            disk.write(source)
            disk.write(bytes(-len(source) % 512))
        kernel, ramdisk = build_environment(
            args.cache, lock, args.offline, len(source), runtime_layer=args.runtime_layer
        )
        (work / "bootstrap").write_bytes(kernel)
        (work / "builder.gz").write_bytes(ramdisk)
        config, image = compile_image(work, args.jobs, runtime_layer=args.runtime_layer)
        sha = digest(image)
        for name, data in (
            ("config", config),
            ("Image", image),
            ("Image.sha256", (sha + "\n").encode()),
        ):
            (work / name).write_bytes(data)
            os.replace(work / name, args.output / name)
        print(sha)


if __name__ == "__main__":
    main()
