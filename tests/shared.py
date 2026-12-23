"""Multiple consenting members, one physical lease, independent command streams."""

import asyncio
import json

from faults import eventually
from harness import Group, Host, options
from lifecycle import expect, project, read_exact, rows
from policies import metrics


async def two_members(host, group):
    planner, coder = await asyncio.gather(
        group.spawn("planner", isolation="shared", request_id="p"),
        group.spawn("coder", image=host.digest, sharing="shared", request_id="c"),
    )
    assert planner.id != coder.id and planner.expires_ms == coder.expires_ms
    assert planner.sharing == coder.sharing == "shared"
    assert planner == await group.spawn("planner", isolation="shared", request_id="p")
    assert len(rows(host, "bind")) == 1
    stats = await group.stats()
    assert stats["config"]["allocated_cpu"] == stats["leases"]["leased"] == 1
    assert stats["usage"]["reserved_bytes"] == 768 << 20
    sample = metrics(host)
    assert sample["agentbox_host_shared_members"] == 2
    assert sample["agentbox_host_reserved_slots"] == sample["agentbox_host_reserved_vcpus"] == 1
    assert {x["id"] for x in stats["agents"]} == {planner.id, coder.id}
    assert (await planner.run(["sh", "-c", "echo checklist >plan"])).code == 0
    assert (await coder.run(["cat", "plan"])).stdout == b"checklist\n"
    private = await group.spawn("external", isolation="auto")
    assert private.sharing == "exclusive"
    assert (await private.run(["test", "!", "-e", "plan"])).code == 0
    assert (await group.stats())["config"]["allocated_cpu"] == 2
    await expect("Conflict", group.spawn("planner"))
    await expect("Conflict", group.spawn("external", sharing="shared"))
    await expect("Conflict", group.spawn("short", isolation="shared", lease_s=1))
    await private.stop()
    await group.wait_reclaimed(private.batch_id)
    await group.resize(cpu=1, memory=768)
    await expect("CapacityExceeded", group.spawn("separate"))
    host.verify_history(host.inspect())
    print("PASS  two first spawns, one charge, distinct private VM, names, resize and cutoff")
    return planner, coder


async def authorization(host, group, planner):
    other = await project(host, "other")
    alternate = await Group.open(group.id, client=host.provision("other-key", principal="team"))
    await expect("StaleLease", other._request("stop", agent=planner.id))
    await expect("PermissionDenied", alternate.spawn("intruder", isolation="shared"))
    await expect("Conflict", alternate.spawn("planner", isolation="shared", request_id="p"))
    untrusted = await alternate.agent(planner.id)
    await expect("PermissionDenied", untrusted.run(["true"]))
    await expect("PermissionDenied", untrusted.stop())
    internal = rows(host, "bind")[0]["agent"]
    await expect("StaleLease", group._request("stop", agent=internal))
    await expect("StaleLease", group.agent(internal))
    await expect(
        "IsolationUnavailable", group.spawn("global", **(host.profile | {"sharing": "shared"}))
    )
    await expect("StaleLease", planner.start(["true"]))
    await expect("InvalidInput", group.open_session("topic", image=host.digest, sharing="shared"))
    await other.delete()
    print("PASS  credential, Group and physical lease boundaries")


async def live(host, group, planner, coder):
    first, second = await asyncio.gather(planner.exec(["cat"]), coder.exec(["cat"]))
    await first.write(b"ab")
    await second.write(b"cd")
    assert await read_exact(first.stdout, 2) == b"ab"
    assert await read_exact(second.stdout, 2) == b"cd"
    await expect("Busy", planner.exec(["true"]))
    host.crash()
    await first.write(b"on")
    assert await read_exact(first.stdout, 2) == b"on"
    host.start()
    assert planner == await group.agent(planner.id)
    await planner.stop(request_id="leave")
    await planner.stop(request_id="leave")
    await expect("StaleLease", first.wait())
    await expect("StaleLease", planner.run(["true"]))
    assert (await group.wait_reclaimed(planner.batch_id)).destroyed == 0
    assert (await group.stats())["usage"]["reserved_bytes"] == 768 << 20
    replacement = await group.spawn("planner", isolation="shared")
    assert replacement.id != planner.id
    await expect("StaleLease", planner.run(["true"]))
    assert (await replacement.run(["cat", "plan"])).stdout == b"checklist\n"
    await second.write(b"rest")
    await second.close_stdin()
    assert (await second.collect()).stdout == b"rest"
    host.verify_history(host.inspect())
    await asyncio.gather(replacement.stop(), coder.stop())
    receipts = await asyncio.gather(
        *(group.wait_reclaimed(a.batch_id) for a in (coder, replacement))
    )
    assert sum(r.destroyed for r in receipts) == 1
    assert not await group.agents()
    assert not rows(host, "quarantine"), rows(host, "quarantine")
    print("PASS  live shim, independent streams, stop during I/O, lane reuse and single settlement")


async def batch(host, group):
    peers = await group.spawn_many([f"p{i}" for i in range(8)], isolation="shared")
    assert len(peers) == 8 and len({a.batch_id for a in peers}) == 1
    assert (await peers[0].run(["test", "!", "-e", "plan"])).code == 0
    await expect("CapacityExceeded", group.spawn("ninth", isolation="shared"))
    inputs = [bytes([i]) * 131072 for i in range(8)]
    result = await asyncio.gather(
        *(a.run(["cat"], stdin=b) for a, b in zip(peers, inputs, strict=True))
    )
    assert [r.stdout for r in result] == inputs
    await asyncio.gather(*(a.stop() for a in peers))
    receipt = await group.wait_reclaimed(peers[0].batch_id)
    assert receipt.destroyed == 1 and not receipt.reset_verified
    host.verify_history(host.inspect(), empty=True)
    print(
        "PASS  full batch, binary isolation, bounded membership, clean replacement and one teardown"
    )


async def interrupted_fence(host, group):
    left, right = await group.spawn_many(["one", "two"], sharing="shared")
    slot = rows(host, "bind")[-1]["slot"]
    reader, writer = await asyncio.open_unix_connection(str(host.db / "slots" / slot / "shim.sock"))
    try:
        # Keep the shim occupied by a non-mutating request while the daemon
        # persists the intent to revoke a single member.
        writer.write(b'\x00{"action":"status"}')
        await writer.drain()
        stopping = asyncio.create_task(left.stop(request_id="closing"))
        await eventually(
            lambda: any(r["member"] == left.id for r in rows(host, "member_fence")), limit=3
        )
        host.crash()
        writer.write(b"\n")
        await writer.drain()
        assert json.loads(await reader.readline())["phase"] == "leased"
        await expect("OutcomeUnknown", stopping)
    finally:
        writer.close()
        await writer.wait_closed()
    assert host.inspect()["groups_mib"] == 768
    host.start()
    await expect("StaleLease", right.run(["true"]))
    await left.stop(request_id="closing")
    assert (await group.wait_reclaimed(right.batch_id)).destroyed == 1
    assert not await group.agents()
    host.verify_history(host.inspect(), empty=True)
    print("PASS  interrupted member revocation retires the VM with its original charge")


async def exercise(args):
    with Host(args, slots=3, pool=False) as host:
        group = await project(host, "team")
        planner, coder = await two_members(host, group)
        await authorization(host, group, planner)
        await live(host, group, planner, coder)
        await batch(host, group)
        await interrupted_fence(host, group)
        leased = await group.spawn_many(["a", "b"], sharing="shared", lease_s=2)
        await eventually(lambda: not host.inspect()["slots"], limit=15)
        assert (await group.wait_reclaimed(leased[0].batch_id)).destroyed == 1
        await group.spawn_many(["a", "b"], sharing="shared")
        await group.delete(force=True)
        host.verify_history(host.inspect(), empty=True)
        print("PASS  deadline and forced deletion reclaim all members")


if __name__ == "__main__":
    asyncio.run(exercise(options()))
