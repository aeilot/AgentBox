"""Mac-only negative admission tests for the pinned native VZ boot profile.

Compile disposable workers in a private directory. No fault switch, mutated
kernel, or predictable seed is added to the runtime or the production image.
Only prewarm is requested. No tenant command is sent to a faulty worker.
"""

import argparse
import asyncio
import subprocess
import tempfile
from pathlib import Path
from types import SimpleNamespace

from harness import ROOT, Host
from template_pool import reject_changed_boot

APPLE = ROOT / "apple"
FAULTS = {
    "missing-activation": ('loader.commandLine += " agentbox.vz_seed=1"', "_ = loader"),
    "missing-record": (
        'loader.commandLine += " agentbox.vz_seed=1"',
        'loader.commandLine += " agentbox.vz_seed=1"\n'
        "            guard let ramdisk, ftruncate(BootRamdisk.fd, ramdisk.offset) == 0 else {\n"
        "                throw WorkerError.invalidConfiguration\n"
        "            }",
    ),
    "bad-record": ("ABX-BOOT-SEED-v1", "ABX-BOOT-SEED-v0"),
    "missing-rng": ("[VZVirtioEntropyDeviceConfiguration()]", "[]"),
}


def build_worker(directory, name, before, after):
    source = (APPLE / "Native/Native.swift").read_text()
    assert source.count(before) == 1, f"stale injection point for {name}"
    native = directory / "Native.swift"
    native.write_text(source.replace(before, after))
    return compile_worker(directory, name, APPLE / "Sources/AgentBoxApple/Worker.swift", native)


def compile_worker(directory, name, shared, native):
    """Compile and sign a disposable diagnostic worker outside the source tree."""
    binary = directory / name
    subprocess.run(
        [
            "xcrun",
            "swiftc",
            "-swift-version",
            "6",
            "-warnings-as-errors",
            "-Osize",
            "-parse-as-library",
            "-target",
            "arm64-apple-macosx26.0",
            "-module-cache-path",
            directory / "swift-cache",
            shared,
            native,
            "-o",
            binary,
        ],
        check=True,
    )
    subprocess.run(
        [
            "codesign",
            "--sign",
            "-",
            "--force",
            "--entitlements",
            APPLE / "virtualization.entitlements",
            binary,
        ],
        check=True,
    )
    subprocess.run(["codesign", "--verify", "--strict", binary], check=True)
    return binary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--image-dir", type=Path, required=True)
    parser.add_argument(
        "--daemon", type=Path, default=ROOT / ".build/boxlite-bench/target/release/agentboxd"
    )
    parser.add_argument("--incompatible-worker", type=Path, action="append", default=[])
    args = parser.parse_args()
    if not __debug__:
        parser.error("enable assertions")
    with tempfile.TemporaryDirectory(prefix="abx-vz-faults-") as private:
        workers = [build_worker(Path(private), name, *edit) for name, edit in FAULTS.items()]
        for worker in [*workers, *args.incompatible_worker]:
            config = SimpleNamespace(
                daemon=args.daemon.resolve(),
                worker=worker.resolve(),
                arch="aarch64",
                accel="apple",
                dev=True,
                cgroup_root=None,
                runtime_layer=True,
                apple_boot_seed=True,
                image_dir=args.image_dir.resolve(),
            )
            with Host(config, slots=1, pool=True, max_resets=1) as host:
                asyncio.run(reject_changed_boot(host))
            print(f"Rejected {worker.name} before publication")


if __name__ == "__main__":
    main()
