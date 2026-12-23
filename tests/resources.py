"""Verify actual delegated kernel settings through a cross-Group handover."""

import asyncio
import json
import sys
from pathlib import Path

from faults import eventually
from harness import Group, Host, options
from lifecycle import expect, project, rows
from policies import metrics

DEFAULT = dict(cpu_weight=100, cpu_burst_us_per_vcpu=0, memory_low_percent=0)
CUSTOM = dict(cpu_weight=240, cpu_burst_us_per_vcpu=25000, memory_low_percent=25)


def check(root, expected):
    (leaf,) = list(Path(root).glob("abx-*"))
    for field, value in {
        "cpu.weight": expected["cpu_weight"],
        "cpu.max.burst": expected["cpu_burst_us_per_vcpu"],
        "memory.low": 768 * expected["memory_low_percent"] // 100 << 20,
    }.items():
        assert int((leaf / field).read_text()) == value, (field, value, (leaf / field).read_text())
    assert (leaf / "cpu.max").read_text().strip() == "100000 100000"
    assert int((leaf / "memory.max").read_text()) == 768 << 20
    return leaf


async def policy(args):
    with Host(args, slots=1, max_resets=2) as host:
        owner = host.provision("red", resources=True)
        red = await Group.create(client=owner, name="tuned", cpu=1, memory=768)
        blue = await project(host, "blue")
        other = host.provision("viewer", principal="red")
        viewer = await Group.open(red.id, client=other)
        await expect("PermissionDenied", viewer.configure_resources(**CUSTOM))
        for k, v in [
            ("cpu_weight", 0),
            ("cpu_weight", 10001),
            ("cpu_burst_us_per_vcpu", 100001),
            ("memory_low_percent", 101),
        ]:
            await expect("InvalidInput", red.configure_resources(**{k: v}))
        if args.dev:
            await expect("Unsupported", red.configure_resources(**CUSTOM))
            await red.delete()
            await blue.delete()
            print("PASS  development service cannot advertise or apply cgroup policy")
            return
        assert (await owner.info())["resource_policy_allowed"]
        assert not (await other.info())["resource_policy_allowed"]
        tuned = await red.configure_resources(**CUSTOM, version=1, request_id="set")
        assert tuned["version"] == 2 and tuned["resource_policy"] == CUSTOM
        assert await red.configure_resources(**CUSTOM, version=1, request_id="set") == tuned
        await expect("Conflict", red.configure_resources(**CUSTOM, version=1))
        await expect("Conflict", red.configure_resources(version=1, request_id="set"))
        await expect("PermissionDenied", viewer.spawn("denied", **host.profile))
        assert not rows(host, "reserve")
        await blue.prewarm(count=1, **host.profile)
        first = await red.spawn("build", warm="required", **host.profile)
        leaf = check(args.cgroup_root, CUSTOM)
        assert (await red.stats())["config"]["resource_policy"] == CUSTOM
        await expect("Conflict", red.configure_resources())
        await expect("PermissionDenied", (await viewer.agent(first.id)).run(["true"]))
        host.verify_history(host.inspect())
        host.crash()
        host.start()
        assert check(args.cgroup_root, CUSTOM) == leaf
        assert (await first.run(["echo", "live"])).stdout == b"live\n"
        await first.stop()
        assert (await red.wait_reclaimed(first.batch_id)).reset_verified == 1
        assert check(args.cgroup_root, DEFAULT) == leaf
        second = await blue.spawn("default", warm="required", **host.profile)
        assert check(args.cgroup_root, DEFAULT) == leaf
        assert len(rows(host, "reserve")) == 1
        assert (await second.run(["true"])).code == 0
        host.verify_history(host.inspect())
        await second.stop()
        await blue.wait_reclaimed(second.batch_id)
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "agentbox",
            "configure-resources",
            red.id,
            "--version",
            "2",
            env=host.env("red"),
            stdout=asyncio.subprocess.PIPE,
        )
        out, _ = await proc.communicate()
        assert proc.returncode == 0 and json.loads(out)["resource_policy"] == DEFAULT
        assert not rows(host, "quarantine")
        await red.delete()
        await blue.delete()
        report = host.verify_history(host.inspect())
        assert report["cross_group_transfers"] == 1
        print(
            "PASS  durable Group policy, kernel readback, credential gate, same leaf cleared at handover"
        )


async def reclaim(args):
    with Host(args, slots=3, pool=False) as host:
        red = await project(host, "red", allow=False)
        blue = await project(host, "blue", allow=False)
        spec = dict(image=host.digest, idle_s=90, lease_s=120)
        idle = await red.open_session("old", **spec)
        active = await red.open_session("active", **spec)
        other = await blue.open_session("old", **spec)
        await idle.park()
        await other.park()
        report = await red.reclaim_idle(request_id="release")
        assert report == dict(retiring=1, reserved_mib=768, vcpus=1)
        assert (await red.wait_reclaimed(idle.agent.batch_id)).destroyed == 1
        await expect("SessionGone", red.open_session("old", require_existing=True, **spec))
        assert (await active.agent.run(["true"])).code == 0
        await active.park()
        assert report == await red.reclaim_idle(request_id="release")
        assert (await red.stats())["leases"]["parked"] == 1
        assert (await blue.stats())["leases"]["parked"] == 1
        assert (await red.reclaim_idle())["retiring"] == 1
        assert (await blue.reclaim_idle())["retiring"] == 1
        assert (await red.reclaim_idle())["retiring"] == 0
        await red.wait_reclaimed(active.agent.batch_id)
        await blue.wait_reclaimed(other.agent.batch_id)
        await red.delete()
        await blue.delete()
        host.verify_history(host.inspect(), empty=True)
        print("PASS  idle-only reclaim respects Group ownership, active work and request replay")


async def pressure(args):
    if args.dev:
        return
    with Host(args, slots=3, pool=False, target=1) as host:
        group = await project(host, "pressure")
        await eventually(lambda: host.pool_status()["states"] == {"ready": 1})
        live = await group.spawn(
            "live", image=host.digest, reuse="fresh", warm="required", lease_s=180
        )
        session = await group.open_session("parked", image=host.digest, idle_s=120)
        await session.park()
        await eventually(lambda: host.pool_status()["states"].get("ready") == 1)
        before = host.inspect()["created"]
        # Trigger the Linux admission boundary without allocating host memory.
        host.crash()
        host.args += ["--min-available-memory-mib", str(1 << 40)]
        host.start()
        status = host.pool_status()
        assert status["memory_pressure"] and status["memory_available_mib"] < 1 << 40
        assert metrics(host)["agentbox_host_memory_pressure"] == 1
        await expect("MemoryPressure", group.prewarm(count=1, **host.profile))
        await expect("MemoryPressure", group.spawn("during", image=host.digest))
        assert (await live.run(["echo", "unaffected"])).stdout == b"unaffected\n"
        assert (await group.wait_reclaimed(session.agent.batch_id)).destroyed == 1
        await eventually(lambda: host.inspect()["slots"] == 1)
        retired = rows(host, "retiring")
        assert [r["from"] for r in retired[-2:]] == ["ready", "leased"], retired
        assert host.inspect()["created"] == before
        host.crash()
        host.args[-1] = "1"
        host.start()
        await eventually(lambda: host.pool_status()["states"].get("ready") == 1)
        assert metrics(host)["agentbox_host_memory_pressure"] == 0
        assert (await live.run(["true"])).code == 0
        await live.stop()
        await group.wait_reclaimed(live.batch_id)
        await group.delete()
        assert not rows(host, "quarantine")
        host.verify_history(host.inspect())
        print(
            "PASS  host memory watermark, shed ready then parked VMs, preserve live work and resume refill"
        )


async def run(args):
    await policy(args)
    await reclaim(args)
    await pressure(args)


if __name__ == "__main__":
    asyncio.run(run(options()))
