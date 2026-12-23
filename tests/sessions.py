"""W5. Private thread continuity and pressure are independent of global inventory."""

import asyncio
import json

from harness import AgentBoxError, Group, Host, Workspace, options
from lifecycle import expect, project, read_exact, rows
from policies import metrics


async def retained(args):
    with Host(args, slots=2, pool=False) as host:
        a = await project(host, "north", allow=False)
        b = await project(host, "south", allow=False)
        spec = dict(image=host.digest, idle_s=30, lease_s=120)
        label = "thread/私有/27"
        await expect("InvalidInput", a.open_session(label, **spec, reuse="global"))
        await expect("SessionGone", a.open_session(label, **spec, require_existing=True))
        first = await a.open_session(label, idle_s=30, lease_s=120, request_id="first")
        replay = await a.open_session(label, **spec, request_id="first")
        assert first == replay and not first.resumed
        await expect("Busy", a.open_session(label, **spec))
        await expect("NotFound", Group.open(a.id, client=host.client("south")))
        # A foreground process and a writer must both prevent handoff.
        foreground = await first.agent.exec(["sh", "-c", "echo active; exec sleep 30"])
        assert await read_exact(foreground.stdout, 7) == b"active\n"
        await expect("Busy", first.park())
        assert await foreground.cancel() == -9
        writer = await Workspace.checkout(first.agent)
        await expect("Busy", first.park())
        await writer.release()
        marker = await first.agent.run(["sh", "-c", "echo owner >/tmp/marker; cat /run/boot_id"])
        assert marker.code == 0 and marker.stdout, marker
        ticket = await first.park_with_receipt(request_id="park")
        until = ticket.retained_until_ms
        assert until == await first.park(request_id="park")
        assert 0 < until <= first.agent.expires_ms
        assert await a.agents() == []
        await expect("StaleLease", first.agent.run(["true"]))
        await expect("StaleLease", first.agent.stop())
        await expect("StaleLease", Workspace.checkout(first.agent))
        stats = await a.stats()
        assert stats["config"]["allocated_cpu"] == 1
        assert stats["leases"]["parked"] == stats["leases"]["leased"] == 1
        assert stats["usage"]["reserved_bytes"] == 768 << 20
        assert host.inspect()["pooled_slots"] == 0
        parked = metrics(host)
        assert (
            parked["agentbox_host_parked_sessions"] == parked["agentbox_host_reserved_slots"] == 1
        )
        assert parked["agentbox_host_reserved_bytes"] == 768 << 20
        host.verify_history(host.inspect())
        host.crash()
        host.start()
        other = await b.open_session(label, **spec)
        assert not other.resumed
        assert (await other.agent.run(["sh", "-c", "test ! -e /tmp/marker"])).code == 0
        again = await Group.open(a.id, client=host.client("north"))

        async def open_again():
            return await again.open_session(label, **spec, require_existing=True)

        race = await asyncio.gather(open_again(), open_again(), return_exceptions=True)
        (second,) = [r for r in race if not isinstance(r, BaseException)]
        (loser,) = [r for r in race if isinstance(r, AgentBoxError)]
        assert loser.code == "Busy"
        assert second.resumed and second.agent.id != first.agent.id
        assert metrics(host)["agentbox_host_parked_sessions"] == 0
        assert second.agent.expires_ms == first.agent.expires_ms
        assert (await again.agents())[0].id == second.agent.id
        assert (
            await second.agent.run(["cat", "/tmp/marker", "/run/boot_id"])
        ).stdout == b"owner\n" + marker.stdout
        await expect("StaleLease", first.agent.run(["true"]))
        await expect("StaleLease", first.agent.stop())
        # Replaying the original receipt cannot reactivate the first handle.
        assert await a.open_session(label, **spec, request_id="first") == first
        assert len(rows(host, "reserve")) == 2
        assert not await ticket.discard(request_id="late")
        later = await second.park_with_receipt()
        assert later.generation != ticket.generation
        assert not await ticket.discard()
        assert not await ticket.discard(request_id="late")
        await expect("StaleLease", second.agent.stop())
        third = await again.open_session(label, **spec, require_existing=True)
        assert third.resumed and third.agent.id not in (second.agent.id, first.agent.id)
        assert not await later.discard()
        final = await third.park_with_receipt()
        assert await final.discard(request_id="end")
        assert await final.discard(request_id="end")
        assert not await final.discard()
        await a.wait_reclaimed(first.agent.batch_id)
        await other.stop()
        await b.wait_reclaimed(other.agent.batch_id)
        await a.delete()
        await b.delete()
        assert label not in json.dumps(host.audit(), ensure_ascii=False)
        host.verify_history(host.inspect(), empty=True)
        print(
            "PASS  private live thread, rotated handles, writer fence, concurrent attach and reboot"
        )


async def pressure(args):
    with Host(args, slots=2, pool=False) as host:
        a = await project(host, "alpha", allow=False)
        b = await project(host, "bravo", allow=False)
        await a.resize(cpu=1, memory=768)
        spec = dict(image=host.digest, idle_s=60)
        idle = await a.open_session("job", **spec)
        await idle.park()
        active = await b.open_session("job", **spec)
        task = await a.spawn("real", image=host.digest)
        assert (await a.wait_reclaimed(idle.agent.batch_id)).destroyed == 1
        await expect("SessionGone", a.open_session("job", **spec, require_existing=True))
        assert (await active.agent.run(["true"])).code == 0
        await task.stop()
        await a.wait_reclaimed(task.batch_id)
        fresh = await a.open_session("job", **spec)
        assert not fresh.resumed
        await fresh.park()
        more = await b.spawn("more", image=host.digest)
        assert (await a.wait_reclaimed(fresh.agent.batch_id)).destroyed == 1
        await more.stop()
        await active.stop()
        await b.wait_reclaimed(more.batch_id)
        await b.wait_reclaimed(active.agent.batch_id)
        short = await a.open_session("deadline", image=host.digest, idle_s=60, lease_s=3)
        assert await short.park() == short.agent.expires_ms
        resumed = await a.open_session("deadline", image=host.digest)
        assert resumed.resumed and resumed.agent.expires_ms == short.agent.expires_ms
        assert (await a.wait_reclaimed(short.agent.batch_id, timeout_s=15)).destroyed == 1
        await expect("StaleLease", resumed.agent.run(["true"]))
        old = await a.open_session("idle", image=host.digest, idle_s=1, lease_s=60)
        await old.park()
        assert (await a.wait_reclaimed(old.agent.batch_id, timeout_s=15)).destroyed == 1
        await expect("SessionGone", a.open_session("idle", **spec, require_existing=True))
        await a.delete()
        await b.delete()
        host.verify_history(host.inspect(), empty=True)
        print("PASS  Group and host pressure, explicit cold start, hard deadline and idle eviction")


async def main():
    args = options()
    await retained(args)
    await pressure(args)


if __name__ == "__main__":
    asyncio.run(main())
