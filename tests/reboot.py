"""Guest-side checks for a disposable Linux host VM booted twice on one scratch disk.

This program never stops the machine. Its external test runner must cut power to
the disposable VM after ABX_REHEARSAL_LIVE, then start a new VM with the same
image, configuration and dedicated scratch volume. Do not use a service disk.
"""

import asyncio
import os
from pathlib import Path

from faults import eventually
from harness import Group, Host, options
from lifecycle import expect, isolation, project, read_exact, rows
from policies import operator

MOUNT = Path("/run/abx-reboot")
STATE = MOUNT / "test" / "state"


def require_lab(args):
    if args.dev or args.accel != "kvm" or not args.cgroup_root or not os.geteuid():
        raise SystemExit("requires non-root Linux KVM with delegated cgroup v2")
    mounts = Path("/proc/self/mountinfo").read_text().splitlines()
    entries = [row for row in mounts if row.split()[4] == str(MOUNT)]
    if len(entries) != 1 or " - ext4 " not in entries[0] or entries[0].split()[3] != "/":
        raise SystemExit("requires a dedicated ext4 test volume")
    if sum(row.split()[2] == entries[0].split()[2] for row in mounts) != 1:
        raise SystemExit("test filesystem is also mounted elsewhere")
    space = os.statvfs(MOUNT)
    if not 640 << 20 < space.f_blocks * space.f_frsize <= 768 << 20:
        raise SystemExit("expected a 768 MiB disposable test disk")
    if STATE.parent.resolve() != STATE.parent or STATE.parent.stat().st_uid != os.geteuid():
        raise SystemExit("expected private disposable test directory")
    if args.phase == "prepare":
        if any(STATE.parent.iterdir()):
            raise SystemExit("prepare requires an empty test directory")
    elif STATE.is_symlink() or not (STATE / "ledger.sqlite").is_file():
        raise SystemExit("missing test state")


async def prepare(host, spec):
    group = await project(host, "before")
    await group.prewarm(count=1, **{k: v for k, v in spec.items() if k != "warm"})
    agent = await group.spawn("active", request_id="first", **spec)
    await isolation([agent], True)
    stream = await agent.exec(["cat"], request_id="live")
    await stream.write(b"before")
    assert await read_exact(stream.stdout, 6) == b"before"
    await group.put("note", b"durable", request_id="store")
    assert host.pool_status()["states"] == {"leased": 1}
    assert (STATE / "ledger.sqlite-wal").stat().st_size > 0
    print("ABX_REHEARSAL_LIVE", flush=True)
    await asyncio.sleep(90)
    raise AssertionError("external VM stop did not happen")


async def recover(host, spec):
    boots = [event["boot"] for event in rows(host, "start")]
    assert len(boots) == 2 and boots[0] != boots[1], "expected a new Linux boot"
    (binding,) = rows(host, "bind")
    await eventually(lambda: host.inspect()["slots"] == 0, limit=20)
    (restart,) = rows(host, "host_restart")
    assert restart["slot"] == binding["slot"] and restart["final_cpu"] is None
    assert restart["pooled"] and host.pool_status()["paused"]
    client = host.provision("restored", principal="before")
    other = await project(host, "other")
    await expect("NotFound", Group.open(binding["group"], client=host.client("other")))
    group = await Group.open(binding["group"], client=client)
    assert await group.get("note") == b"durable" and not await group.agents()
    await expect("Conflict", group.put("note", b"changed", request_id="store"))
    receipt = await group.wait_reclaimed("first")
    assert (receipt.destroyed, receipt.reset_verified) == (1, 0)
    usage = (await group.stats())["usage"]
    assert usage["reserved_bytes"] == 0 and not usage["complete"]
    assert usage["cpu_us"] is None and usage["measured_cpu_us"] == 0
    assert host.inspect()["settled_cpu_us"]["unknown_intervals"] == 1
    assert host.pool_status()["last_unknown_cpu_seq"] > 0
    assert not (STATE / "slots" / binding["slot"]).exists()
    await expect("PermissionDenied", other.spawn("blocked", **spec))
    operator(host, "pool-resume")
    old = await group.spawn("active", request_id="first", **spec)
    assert old.id == binding["agent"]
    await expect("StaleLease", old.exec(["id"]))
    assert len(rows(host, "bind")) == 1 and len(rows(host, "exec")) == 2
    await other.prewarm(count=1, **{k: v for k, v in spec.items() if k != "warm"})
    new = await other.spawn("next", **spec)
    await isolation([new], False)
    assert rows(host, "bind")[-1]["slot"] != binding["slot"]
    operator(host, "pool-drain")
    await new.stop()
    assert (await other.wait_reclaimed(new.batch_id)).destroyed == 1
    assert (await other.stats())["usage"]["complete"]
    await group.delete()
    await other.delete()
    result = host.inspect()
    assert result["ledger"] == "ok" and result["created"] == result["destroyed"] == 2
    assert not result["slots"] and not result["reserved_mib"]
    assert result["settled_cpu_us"]["unknown_intervals"] == 1
    assert host.verify_history(result, empty=True)["unknown_intervals"] == 1
    print(
        "PASS  new boot, pool fenced, durable object, no replay, one unknown CPU interval and fresh VM"
    )


def arguments(parser):
    parser.add_argument("--phase", choices=("prepare", "recover"), required=True)
    parser.add_argument("--strategy", choices=("snapshot", "replace"), required=True)


if __name__ == "__main__":
    args = options(arguments)
    require_lab(args)
    snapshot = args.strategy == "snapshot"
    instance = Host(args, slots=1, pool=snapshot, target=0 if snapshot else 1)
    instance.args[instance.args.index("--state-dir") + 1] = STATE
    instance.db = STATE
    profile = dict(instance.profile, warm="required", reuse="global" if snapshot else "fresh")
    with instance:
        asyncio.run((prepare if args.phase == "prepare" else recover)(instance, profile))
