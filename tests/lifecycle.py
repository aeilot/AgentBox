"""Real VMs only. Exercise authorization, counter boundaries, revocation and crash recovery."""

import asyncio
import json
import os
from pathlib import Path

from harness import AgentBoxError, Client, Group, Host, options


async def expect(code, call):
    try:
        await call
    except AgentBoxError as error:
        assert error.code == code, (code, error)
    else:
        raise AssertionError(f"expected {code}")


async def read_exact(output, size):
    data = bytearray()
    async with asyncio.timeout(10):
        while len(data) < size:
            chunk = await output.read(size - len(data))
            assert chunk, "early EOF"
            data.extend(chunk)
    return bytes(data)


def rows(host, kind):
    return [r["details"] for r in host.audit() if r["kind"] == kind]


async def project(host, name, *, allow=True):
    client = host.provision(name, allow)
    return await Group.create(
        client=client, name="same", cpu=3, memory="2304MiB", request_id="create"
    )


async def check_config(host, a, b):
    client = host.client("alice")
    assert (
        await Group.create(client=client, name="same", cpu=3, memory=2304, request_id="create")
    ).id == a.id
    await expect(
        "Conflict",
        Group.create(client=client, name="changed", cpu=3, memory=2304, request_id="create"),
    )
    await expect("PermissionDenied", Client(host.socket, "0" * 64).info())
    await expect("NotFound", Group.open(b.id, client=client))
    assert len(await client.groups()) == 1
    await a.put("keep", b"alice-secret", request_id="put")
    await b.put("keep", b"bob-secret")
    assert await a.get("keep") == b"alice-secret"
    assert await b.get("keep") == b"bob-secret"
    await expect("Conflict", a.put("keep", b"modified", request_id="put"))
    assert (await a.resize(cpu=4, version=1))["version"] == 2
    await expect("Conflict", a.resize(cpu=1, version=1))
    await a.resize(cpu=3)
    denied = await project(host, "restricted", allow=False)
    await expect("PermissionDenied", denied.prewarm(count=1, **host.profile))
    await expect("PermissionDenied", denied.spawn("r", **host.profile))
    await denied.delete()
    for change in (
        {"isolation": "shared"},
        {"guest_memory": "1GiB"},
        {"network": "open"},
        {"image": "sha256:" + "0" * 64},
        {"sharing": "shared"},
    ):
        await expect("IsolationUnavailable", a.spawn("r", **(host.profile | change)))
    await expect("InvalidInput", a.spawn("r", warm="required", image=host.digest))
    await expect("InvalidInput", a.spawn_many(("twice", "twice"), **host.profile))
    await expect("PoolTimeout", b.spawn("required", warm="required", timeout_s=1, **host.profile))
    assert not rows(host, "reserve")


def verify_leaf(root, sid, pid):
    leaf = Path(root) / ("abx-" + sid)
    assert str(pid) in (leaf / "cgroup.procs").read_text().splitlines()
    expected = {
        "memory.max": str(768 * 1048576),
        "cpu.max": "100000 100000",
        "memory.swap.max": "0",
        "pids.max": "128",
        "memory.oom.group": "1",
    }
    assert all((leaf / k).read_text().strip() == v for k, v in expected.items())
    status = dict(
        line.split(":", 1) for line in Path(f"/proc/{pid}/status").read_text().splitlines()
    )
    assert status["NoNewPrivs"].strip() == "1" and status["Seccomp"].strip() == "2"
    assert int(status["Seccomp_filters"]) >= 2
    assert int(status["Uid"].split()[1]) == os.geteuid() != 0
    fd_dir = Path(f"/proc/{pid}/fd")
    for fd in fd_dir.iterdir():
        try:
            target = os.readlink(fd)
        except FileNotFoundError:
            continue
        assert not any(
            v in target for v in ("baseline.qcow2", "state.qcow2", "ledger.sqlite", "/credentials/")
        )
    return leaf


def verify_kernel(host, root):
    for slot in rows(host, "prepared"):
        sid = slot["slot"]
        pid = slot["proof"]["vm_pid"]
        verify_leaf(root, sid, pid)
    print("PASS  cgroup v2, no_new_privs, unprivileged QEMU, seccomp, detached baseline")


async def stream_recovery(host, group, agent):
    context = dict(cwd="/workspace", env={"COLOR": "blue", "LABEL": "with space"})
    io = await agent.exec(["cat"], **context, request_id="stream")
    await expect("Busy", agent.exec(["id"]))
    payload = bytes(range(256)) * 512
    await io.write(payload)
    assert await read_exact(io.stdout, len(payload)) == payload
    host.crash()
    # The old process is dead. Exercise the original descriptor before restarting.
    await io.write(b"during-outage\x00")
    assert await read_exact(io.stdout, 14) == b"during-outage\x00"
    await asyncio.to_thread(host.start)
    await io.write(b"after-recovery")
    await io.close_stdin()
    result = await io.collect()
    assert result.code == 0 and result.stdout == b"after-recovery" and not result.stderr
    await expect("OutcomeUnknown", agent.exec(["cat"], **context, request_id="stream"))
    await expect("Conflict", agent.exec(["cat"], request_id="stream"))
    again = await Group.open(group.id, client=host.client("alice"))
    assert (await again.agent(agent.id)).batch_id == "alice-batch"
    assert await again.get("keep") == b"alice-secret"
    assert (await again.stats())["config"]["version"] == 3
    print("PASS  binary I/O across daemon SIGKILL and reattachment without replay")


async def isolation(agents, mark):
    script = """
import json, os, socket
from pathlib import Path
identity=Path('/etc/machine-id').read_text().strip()
assert Path('/proc/sys/kernel/random/boot_id').read_text().strip().replace('-','') == identity
assert socket.gethostname() == 'guest-'+identity[:12]
assert os.getuid()==os.getgid()==65534
assert not os.access('/dev/vport0p1',os.R_OK|os.W_OK)
assert set(os.listdir('/sys/class/net')) <= {'lo'}
assert not any(name.startswith('AGENTBOX_') for name in os.environ)
assert 'COLOR' not in os.environ and 'LABEL' not in os.environ
assert not Path('/workspace/marker').exists() and not Path('/tmp/marker').exists()
print(json.dumps([identity,os.urandom(32).hex()]))
"""
    if mark:
        script += """
Path('/workspace/marker').write_text('alice-secret')
Path('/tmp/marker').write_text('alice-secret')
"""
    results = await asyncio.gather(*(a.run(["python3", "-c", script]) for a in agents))
    assert all(r.code == 0 for r in results), results
    return [json.loads(r.stdout) for r in results]


async def test(host, args):
    a, b = await project(host, "alice"), await project(host, "bob")
    await check_config(host, a, b)
    print("PASS  principal isolation, durable objects, profile denial, warm-required miss")
    await asyncio.gather(*(a.prewarm(count=3, **host.profile) for _ in range(4)))
    names = ("coder", "reviewer", "tester")
    opts = dict(warm="required", **host.profile)
    first = await a.spawn_many(names, request_id="alice-batch", **opts)
    assert first == await a.spawn_many(names, request_id="alice-batch", **opts)
    assert len(rows(host, "reserve")) == 3
    if not args.dev:
        verify_kernel(host, args.cgroup_root)
    await expect("Conflict", a.delete())
    await expect("CapacityExceeded", a.resize(memory="2GiB"))
    await expect("CapacityExceeded", a.spawn("extra", **host.profile))
    await expect("PoolTimeout", b.spawn_many(names, timeout_s=1, **opts))
    snapshot = await a.stats()
    assert snapshot["usage"]["reserved_bytes"] == 2304 * 1048576
    assert snapshot["config"]["allocated_cpu"] == snapshot["leases"]["leased"] == 3
    assert "vm_pid" not in json.dumps(snapshot)
    before = await isolation(first, True)
    await stream_recovery(host, a, first[0])
    bulk = bytes(range(256)) * 8192
    echo = await first[0].run(["sh", "-c", "sleep 0.3; cat"], stdin=bulk, timeout_s=30)
    assert echo.code == 0 and echo.stdout == bulk
    print("PASS  2 MiB of binary input with a delayed reader and bounded guest buffering")
    result = await first[0].run(["sh", "-c", "cat marker; echo error >&2; exit 19"])
    assert (result.code, result.stdout, result.stderr) == (19, b"alice-secret", b"error\n")
    result = await first[0].run(["does-not-exist"])
    assert result.code == 127 and result.stderr
    assert await (await first[0].exec(["sleep", "30"])).cancel() != 0
    result = await first[0].run(["sleep", "30"], timeout_s=1)
    assert result.code != 0
    await asyncio.gather(*(agent.stop(request_id="release") for agent in first))
    report = await a.wait_reclaimed("alice-batch")
    assert (report.reset_verified, report.destroyed) == (3, 0)
    settled = await a.stats()
    assert settled["usage"]["reserved_bytes"] == settled["config"]["allocated_cpu"] == 0
    if args.cgroup_root:
        assert settled["usage"]["complete"] and settled["usage"]["cpu_us"] > 0
        assert settled["usage"]["memory_peak_sampled_bytes"] > 0
        assert settled["usage"]["cpu_us"] == sum(r["cpu_us"] for r in rows(host, "revoked"))
    else:
        assert not settled["usage"]["complete"] and settled["usage"]["cpu_us"] is None
    second = await b.spawn_many(names, request_id="bob-batch", **opts)
    await expect("StaleLease", first[0].exec(["id"]))
    await expect("StaleLease", host.client("alice").request("stop", group=a.id, agent=second[0].id))
    await first[0].stop(request_id="release")
    await first[0].stop()
    await a.delete(force=True, request_id="delete")
    await a.delete(force=True, request_id="delete")
    after = await isolation(second, False)
    assert len({p[0] for p in before + after}) == len({p[1] for p in before + after}) == 6
    assert await b.get("keep") == b"bob-secret"
    assert len(await b.agents()) == 3
    await asyncio.gather(*(agent.stop() for agent in second))
    # Do not call wait_reclaimed first. Deletion must wait for every remaining
    # reset independently of the transfer of the charge back to the pool.
    await b.delete()
    audit = host.audit()
    deleted = next(
        row["seq"] for row in audit if row["kind"] == "deleted" and row["details"]["group"] == b.id
    )
    receipts = {row["details"]["agent"]: row["seq"] for row in audit if row["kind"] == "reset_ok"}
    assert all(receipts[agent.id] < deleted for agent in second)
    await expect("NotFound", Group.open(b.id, client=host.client("bob")))
    assert len(rows(host, "reserve")) == 3 and len(rows(host, "reset_ok")) == 6
    assert not rows(host, "destroyed") and "alice-secret" not in json.dumps(host.audit())
    print("PASS  old handles, data markers, entropy, private audit, versioned quota and teardown")
    print("PASS  group deletion follows all reset receipts even without wait_reclaimed")


if __name__ == "__main__":
    args = options()
    with Host(args) as host:
        asyncio.run(test(host, args))
