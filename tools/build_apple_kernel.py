#!/usr/bin/env python3
"""Build a VZ kernel in a disposable offline arm64 VM."""

import argparse
import io
import json
import os
import stat
import subprocess
import tarfile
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


def verify_config(data, *, runtime_layer=False, vz_boot_seed=False):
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
    if vz_boot_seed:
        if not runtime_layer or active.get("CONFIG_LOCALVERSION") != '"-agentbox-vzseed1"':
            raise ValueError("missing VZ boot seed ABI")
        for name in (
            "HW_RANDOM",
            "KFENCE",
            "CRYPTO_JITTERENTROPY",
            "HIGH_RES_TIMERS",
            "RD_LZ4",
            "VMGENID",
        ):
            if active.get("CONFIG_" + name) != "y":
                raise ValueError(f"missing CONFIG_{name}")


def patch_vz_sources(fs, source, archive):
    """Stage only the two pinned files. The builder verifies both patched digests."""
    names = ("init/main.c", "drivers/virtio/virtio_pci_modern.c")
    prefix = archive.removesuffix(".tar.xz") + "/"
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        pending = {prefix + name: root / name for name in names}
        with tarfile.open(fileobj=io.BytesIO(source), mode="r|xz") as bundle:
            for item in bundle:
                path = pending.pop(item.name, None)
                if path is None:
                    continue
                if not item.isfile() or not 0 < item.size < 1 << 20:
                    raise ValueError("invalid kernel patch input")
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(bundle.extractfile(item).read())
                if not pending:
                    break
        if pending:
            raise ValueError("missing kernel patch inputs")
        subprocess.run(
            ["/usr/bin/patch", "-f", "-F0", "-p1", "-i", RECIPE / "vz-boot.patch"],
            cwd=root,
            check=True,
        )
        for name in names:
            fs.add("vz/" + name, (root / name).read_bytes())


def build_environment(cache, lock, offline, source, *, runtime_layer=False, vz_boot_seed=False):
    fs = tools_archive(cache, lock, offline)
    for tool in "sh awk hostname which mktemp getopt ash hexdump modprobe".split():
        if not any(f"{base}/{tool}" in fs.entries for base in ("usr/bin", "bin")):
            fs.symlink("bin/" + tool, "busybox")
    for name in "tmp run root sys dev proc var src opt".split():
        fs.add(name, mode=stat.S_IFDIR | 0o755)
    fs.add("etc/passwd", b"root:x:0:0:root:/root:/bin/sh\n")
    fs.add("etc/group", b"root:x:0:root\n")
    fs.add("init", (RECIPE / "init").read_bytes(), stat.S_IFREG | 0o755)
    if vz_boot_seed:
        fs.add("vz-boot-seed.h", (RECIPE / "vz-boot-seed.h").read_bytes())
        patch_vz_sources(fs, source, lock["kernel"])
    prefix = b"runtime_layer=1\n" if runtime_layer else b""
    fs.add("configure.sh", prefix + (RECIPE / "configure.sh").read_bytes())
    fs.add("source-size", str(len(source)).encode())

    kernel = bootstrap(fs, cache, offline)
    return kernel, fs.pack(level=1)


def compile_image(work, jobs, *, runtime_layer=False, vz_boot_seed=False):
    run_builder(work, jobs, memory_mib=4096, timeout=1800)
    outputs = read_outputs(work, {".config": 1 << 20, "arch/arm64/boot/Image": 60 << 20})
    config = outputs[".config"]
    verify_config(config, runtime_layer=runtime_layer, vz_boot_seed=vz_boot_seed)
    image = outputs["arch/arm64/boot/Image"]
    if image[56:60] != b"ARM\x64":
        raise ValueError("expected a raw arm64 Image")
    if vz_boot_seed and b"AgentBox invalid VZ boot record" not in image:
        raise ValueError("VZ kernel lacks boot record support")
    return config, image


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cache", type=Path, default=ROOT / ".build/downloads")
    parser.add_argument("--output", type=Path, default=ROOT / ".build/apple-kernel")
    parser.add_argument("--offline", action="store_true")
    parser.add_argument("--runtime-layer", action="store_true", help="allow read-only SquashFS")
    parser.add_argument(
        "--vz-boot-seed", action="store_true", help="require fresh boot entropy from native VZ"
    )
    parser.add_argument("--jobs", type=int, default=4, choices=range(1, 9))
    args = parser.parse_args()
    if args.vz_boot_seed and not args.runtime_layer:
        parser.error("--vz-boot-seed requires --runtime-layer")
    profile = dict(runtime_layer=args.runtime_layer, vz_boot_seed=args.vz_boot_seed)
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
        kernel, ramdisk = build_environment(args.cache, lock, args.offline, source, **profile)
        (work / "bootstrap").write_bytes(kernel)
        (work / "builder.gz").write_bytes(ramdisk)
        config, image = compile_image(work, args.jobs, **profile)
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
