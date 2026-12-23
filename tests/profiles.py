"""W4. Verify two approved guest images and shapes on one host, including billing."""

import asyncio
import json
import subprocess
import sys
from pathlib import Path

from harness import ROOT, Host, options
from lifecycle import expect, project, rows
from policies import metrics

sys.path.insert(0, str(ROOT / "tools"))
from build_guest import Archive, digest  # noqa: E402


def secondary(host):
    path = host.root / "tools"
    path.mkdir()
    extra = Archive()
    extra.add("opt/app/version", b"tools-1\n")
    initrd = (host.image_dir / "initrd.gz").read_bytes() + extra.pack()
    kernel = (host.image_dir / "kernel").read_bytes()
    image = "sha256:" + digest((digest(kernel) + ":" + digest(initrd)).encode())
    (path / "kernel").write_bytes(kernel)
    (path / "initrd.gz").write_bytes(initrd)
    return dict(
        image_dir=str(path),
        image_digest=image,
        vcpus=2,
        guest_memory_mib=1024,
        slot_memory_mib=1280,
    )


def configured(args):
    host = Host(args, slots=3, pool=False, target=1)
    path = host.root / "profiles.json"
    host.args.extend(["--host-vcpus", "3", "--profiles-file", path])
    spec = secondary(host)
    for invalid in (
        [spec, spec],
        [spec | {"slot_memory_mib": 1024}],
        [spec | {"vcpus": 4}],
        [spec | {"image_digest": host.digest}],
        [spec | {"network": "open"}],
    ):
        path.write_text(json.dumps(invalid))
        result = subprocess.run([args.daemon, "doctor", *host.args[2:]], capture_output=True)
        assert result.returncode, invalid
    path.write_text(json.dumps([spec]))
    return host, dict(image=spec["image_digest"], vcpus=2, guest_memory="1GiB", reuse="fresh")


async def verify(agent, *, large):
    code = """
import os
from pathlib import Path
print(os.cpu_count(), int(Path('/proc/meminfo').read_text().split()[1]) // 1024)
marker = Path('/opt/app/version')
if marker.exists():
    print(marker.read_text().strip())
"""
    probe = await agent.run(["python3", "-c", code], cwd="/workspace")
    assert probe.code == 0, probe
    first, *rest = probe.stdout.splitlines()
    cpu, ram = map(int, first.split())
    assert cpu == (2 if large else 1), probe
    assert 780 < ram <= 1024 if large else 320 < ram <= 512, probe
    assert rest == ([b"tools-1"] if large else []), probe
    return cpu, ram


def verify_limits(args):
    if args.cgroup_root:
        roots = list(Path(args.cgroup_root).glob("abx-*"))
        limits = {
            (
                p.joinpath("cpu.max").read_text().strip(),
                int(p.joinpath("memory.max").read_text()),
            )
            for p in roots
        }
        assert limits == {("100000 100000", 768 << 20), ("200000 100000", 1280 << 20)}, limits


async def mixed(args):
    host, spec = configured(args)
    with host:
        a = await project(host, "owner")
        b = await project(host, "other")
        info = await host.client("owner").info()
        assert len(info["profiles"]) == 2 and str(host.root) not in json.dumps(info)
        assert info["profiles"][1]["slot_memory_mib"] == 1280
        for change in (
            dict(vcpus=1),
            dict(image=host.digest),
            dict(network="enabled"),
            dict(guest_memory=512),
        ):
            await expect("IsolationUnavailable", a.spawn("bad", **(spec | change)))
        await expect("CapacityExceeded", a.spawn_many(["a", "b"], **spec))
        await expect("CapacityExceeded", a.prewarm(count=2, **spec))
        await expect("PoolTimeout", a.spawn("wrong", warm="required", timeout_s=1, **spec))
        assert not rows(host, "bind")
        await a.prewarm(count=1, **spec)
        large = await a.spawn("large", warm="required", **spec)
        small = await a.spawn("small", warm="required", image=host.digest, reuse="fresh")
        shapes = await asyncio.gather(verify(large, large=True), verify(small, large=False))
        report = host.inspect()
        assert report["groups_vcpus"] == report["reserved_vcpus"] == 3
        assert report["groups_mib"] == report["reserved_mib"] == 2048
        stats = await a.stats()
        assert stats["config"]["allocated_cpu"] == 3 and stats["leases"]["leased"] == 2
        assert stats["usage"]["reserved_bytes"] == 2048 << 20
        host.verify_history(report)
        verify_limits(args)
        await expect("CapacityExceeded", a.resize(cpu=2))
        await expect("CapacityExceeded", a.resize(memory=2047))
        await expect("PoolTimeout", b.spawn("extra", image=host.digest, timeout_s=1))
        assert host.inspect()["created"] == 2
        host.crash()
        host.start()
        assert await verify(large, large=True) == shapes[0]
        await large.stop()
        await a.wait_reclaimed(large.batch_id)
        assert (await a.stats())["config"]["allocated_cpu"] == 1
        private = await b.spawn("private", **(spec | dict(reuse="none")))
        await verify(private, large=True)
        sample = metrics(host)
        assert sample["agentbox_host_capacity_slots"] == sample["agentbox_host_capacity_vcpus"] == 3
        assert sample["agentbox_host_capacity_bytes"] == 2304 << 20
        assert sample["agentbox_host_reserved_slots"] == 2
        assert sample["agentbox_host_reserved_vcpus"] == 3
        assert sample["agentbox_host_reserved_bytes"] == 2048 << 20
        assert sample['agentbox_pool_reserved_vcpus{payer="groups"}'] == 1
        assert sample['agentbox_pool_reserved_bytes{payer="groups"}'] == 768 << 20
        await asyncio.gather(private.stop(), small.stop())
        await a.wait_reclaimed(small.batch_id)
        await b.wait_reclaimed(private.batch_id)
        info = host.env("owner")
        assert info["AGENTBOX_IMAGE_DIGEST"] != spec["image"]
        # The CLI automatically reserves enough overhead for the selected shape.
        output = await asyncio.to_thread(
            subprocess.run,
            [
                sys.executable,
                "-m",
                "agentbox",
                "run",
                *(["--allow-dev"] if args.dev else []),
                "--image",
                spec["image"],
                "--vcpus",
                "2",
                "--guest-memory",
                "1GiB",
                "--",
                "cat",
                "/opt/app/version",
            ],
            env=info,
            capture_output=True,
            timeout=90,
        )
        assert output.returncode == 0 and output.stdout == b"tools-1\n", output.stderr
        await a.delete()
        await b.delete()
        assert host.inspect()["groups_vcpus"] == host.inspect()["groups_mib"] == 0
        host.verify_history(host.inspect())
        print("PASS  two pinned guest digests, actual (vCPU, MiB)", shapes)
        print("PASS  exact warm matching, atomic budgets, cgroup leaves, recovery and handoff")


if __name__ == "__main__":
    asyncio.run(mixed(options()))
