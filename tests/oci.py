"""Boot an actual two-layer OCI application built from the pinned Alpine cache."""

import asyncio
import io
import json
import subprocess
import sys
import tarfile

from harness import ROOT, Host, options
from lifecycle import project
from test_oci import layout

sys.path.insert(0, str(ROOT / "tools"))
from build_guest import fetch  # noqa: E402


def build(args, host):
    lock = json.loads((ROOT / "guest/packages.lock.json").read_text())
    binaries = []
    for pkg, checksum in lock[args.arch].items():
        if not pkg.startswith(("busybox-", "musl-")):
            continue
        data = fetch(
            ROOT / ".build/downloads" / args.arch,
            lock["release"],
            args.arch,
            pkg,
            checksum,
            offline=True,
        )
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
            for item in tar:
                if item.isfile() and (
                    item.name == "bin/busybox" or item.name.startswith("lib/ld-musl-")
                ):
                    binaries.append((item.name, tar.extractfile(item).read()))
    assert len(binaries) == 2
    root = host.root / "layout"
    manifest = layout(root, arch=args.arch, binaries=binaries)
    dest = host.root / "built-image"
    image = subprocess.check_output(
        [
            sys.executable,
            "-I",
            ROOT / "tools/build_guest.py",
            "--arch",
            args.arch,
            "--output",
            dest,
            "--offline",
            "--oci-layout",
            root,
            "--oci-manifest",
            manifest,
        ],
        text=True,
    ).strip()
    assert image != host.digest
    path = host.root / "catalog.json"
    path.write_text(
        json.dumps(
            [
                dict(
                    image_dir=str(dest),
                    image_digest=image,
                    vcpus=1,
                    guest_memory_mib=512,
                    slot_memory_mib=768,
                )
            ]
        )
    )
    host.args.extend(["--profiles-file", path])
    return image


async def exercise(host, image, args):
    group = await project(host, "app", allow=False)
    async with group.lease("run", image=image) as agent:
        default = await agent.run_application()
        assert default.code == 0 and default.stdout == b"default:verified:/workspace\n", default
        override = await agent.run_application(
            ['echo "$FLAVOR"; /bin/busybox id -u'], env={"FLAVOR": "changed"}
        )
        assert override.code == 0 and override.stdout == b"changed\n65534\n", override
        assert (await agent.run(["cat", "result"])).stdout == b"default\n"
        assert (await agent.run(["sh", "-c", 'test -z "$FLAVOR"'])).code == 0
    await group.delete()
    result = await asyncio.to_thread(
        subprocess.run,
        [
            sys.executable,
            "-m",
            "agentbox",
            "run",
            *(["--allow-dev"] if args.dev else []),
            "--image",
            image,
            "--application",
            "--env",
            "FLAVOR=cli",
        ],
        env=host.env("app"),
        capture_output=True,
        timeout=80,
    )
    assert result.returncode == 0 and result.stdout == b"cli:verified:/workspace\n", result
    host.verify_history(host.inspect(), empty=True)
    print("PASS  pinned two-layer OCI, entrypoint, Cmd, uid, workspace, CLI and cleanup")


if __name__ == "__main__":
    args = options()
    host = Host(args, slots=1, pool=False)
    image = build(args, host)
    with host:
        asyncio.run(exercise(host, image, args))
