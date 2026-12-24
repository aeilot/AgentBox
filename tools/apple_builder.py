"""Package and run trusted inputs in a disposable, offline Apple Silicon build VM."""

import gzip
import io
import json
import subprocess
import tarfile
from pathlib import Path

from build_guest import GUEST, ROOT, Archive, fetch, kernel_image

RECIPE = ROOT / "apple/kernel"
ARCH = "aarch64"


def tools_archive(cache, lock, offline):
    fs = Archive()
    for name, sha in lock["packages"].items():
        data = fetch(cache / "apple-kernel", lock["release"], ARCH, name, sha, offline)
        fs.add_apk(
            data,
            lambda path: (
                path.startswith(("bin/", "usr/", "lib/", "etc/", "sbin/"))
                and not path.startswith(("usr/share/doc/", "usr/share/man/"))
            ),
        )
    return fs


def bootstrap(fs, cache, offline):
    guest = json.loads((GUEST / "packages.lock.json").read_text())
    name = next(name for name in guest[ARCH] if name.startswith("linux-virt-"))
    apk = fetch(cache / ARCH, guest["release"], ARCH, name, guest[ARCH][name], offline)
    with tarfile.open(fileobj=io.BytesIO(apk), mode="r:gz") as package:
        for item in package:
            if item.name.startswith("boot/config-"):
                fs.add("kernel.config", package.extractfile(item).read())
            elif item.name.endswith(("/rng-core.ko.gz", "/virtio-rng.ko.gz", "/virtio_blk.ko.gz")):
                fs.add(Path(item.name).stem, gzip.decompress(package.extractfile(item).read()))
    return kernel_image(apk, ARCH)


def run_builder(work, jobs, memory_mib, timeout):
    with (work / "out.raw").open("xb") as output:
        output.truncate(64 << 20)
    subprocess.run(
        [
            "qemu-system-aarch64",
            "-machine",
            "virt,accel=hvf,gic-version=3",
            "-cpu",
            "host",
            "-smp",
            str(jobs),
            "-m",
            str(memory_mib),
            "-nodefaults",
            "-no-reboot",
            "-nographic",
            "-serial",
            "stdio",
            "-monitor",
            "none",
            "-nic",
            "none",
            "-kernel",
            "bootstrap",
            "-initrd",
            "builder.gz",
            "-append",
            "console=ttyAMA0 quiet panic=-1",
            "-drive",
            "if=virtio,file=source.raw,format=raw,readonly=on",
            "-drive",
            "if=virtio,file=out.raw,format=raw",
        ],
        cwd=work,
        check=True,
        timeout=timeout,
        stdin=subprocess.DEVNULL,
    )


def read_outputs(work, limits):
    # Never extract arbitrary guest-selected paths to the host.
    with tarfile.open(work / "out.raw", mode="r:") as result:

        def read(name, limit):
            item = result.getmember(name)
            if not item.isfile() or not 0 < item.size <= limit:
                raise ValueError(f"bad builder output {name}")
            return result.extractfile(item).read()

        return {name: read(name, limit) for name, limit in limits.items()}
