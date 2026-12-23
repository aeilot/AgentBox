"""Crash our temporary daemon at three handover boundaries with another Group live."""

import asyncio
import json

from accounting import verify_cpu
from faults import eventually, shim_status
from harness import AgentBoxError, Host, options
from lifecycle import expect, isolation, project, read_exact, rows
from policies import operator


async def echo(stream, stage):
    data = stage.encode()
    await stream.write(data)
    assert await read_exact(stream.stdout, len(data)) == data


async def recover(host, stream, slot, stage, *, still_charged):
    # Until teardown, the interrupted reservation and the unrelated lease
    # must both remain in the ledger even if the shim reports a clean VM.
    report = host.inspect()
    assert report["states"][stage]["count"] == 1, report
    assert report["reserved_mib"] == 2 * 768
    assert report["groups_mib"] == (2 if still_charged else 1) * 768
    assert report["pool_mib"] == (0 if still_charged else 768)
    await echo(stream, stage)
    await asyncio.to_thread(host.start)
    await eventually(lambda: host.pool_status()["states"] == {"leased": 1})
    await echo(stream, f"recovered-{stage}")
    report = host.inspect()
    assert report["ledger"] == "ok" and report["groups_mib"] == report["reserved_mib"] == 768
    assert not (host.db / "slots" / slot).exists()
    (incident,) = [q for q in rows(host, "quarantine") if q["slot"] == slot]
    assert incident["reason"] == "incomplete_transition" and not incident["oom_kills"]
    assert len([r for r in rows(host, "destroyed") if r["slot"] == slot]) == 1
    assert not any(r["slot"] == slot for r in rows(host, "reset_ok"))
    print(f"PASS  interrupted {stage}, original payer retained until teardown, live peer preserved")


async def interrupt_preparation(host, stream, group):
    await group.prewarm(count=1, **host.profile)
    slot = rows(host, "reserve")[-1]["slot"]
    directory = host.db / "slots" / slot
    await eventually((directory / "vmm/vmm.pid").exists)
    host.crash()
    # The independent shim can finish boot. Its proof never committed.
    await eventually((directory / "shim.sock").exists)
    assert (await shim_status(host, slot))["phase"] == "ready"
    assert not any(r["slot"] == slot for r in rows(host, "prepared"))
    await recover(host, stream, slot, "preparing", still_charged=False)


async def interrupt_drain(host, agent, slot):
    # Keep an ordinary status request in progress until the stop intent
    # commits. No Drain acknowledgement can pass it on this serial shim.
    reader, writer = await asyncio.open_unix_connection(str(host.db / "slots" / slot / "shim.sock"))
    try:
        writer.write(b'\x00{"action":"status"}')
        await writer.drain()
        stop = asyncio.create_task(agent.stop(request_id="close"))
        await eventually(lambda: host.pool_status()["states"].get("draining") == 1, limit=3)
        host.crash()
        writer.write(b"\n")
        await writer.drain()
        status = json.loads(await reader.readline())
        assert status["phase"] == "leased" and status["lease"] == agent.id
        await expect("OutcomeUnknown", stop)
        assert not any(r["agent"] == agent.id for r in rows(host, "revoked"))
    finally:
        writer.close()
        await writer.wait_closed()


async def interrupt_restore(host, agent, slot):
    # Creation of the disposable working copy proves that the revocation
    # commit happened and that the reset RPC reached the shim.
    work = host.db / "slots" / slot / "vmm/state.qcow2"
    assert not work.exists()
    stop = asyncio.create_task(agent.stop(request_id="close"))
    async with asyncio.timeout(10):
        while not work.exists():  # noqa: ASYNC110 - external QEMU restore
            await asyncio.sleep(0.002)
    host.crash()
    try:
        await stop
    except AgentBoxError as exc:
        # Client delivery and the reset start are independent after revocation.
        assert exc.code == "OutcomeUnknown", exc
    async with asyncio.timeout(15):
        ready = await shim_status(host, slot)
    assert ready["phase"] == "ready" and ready["proof"]["generation"] == 1
    assert not work.exists()
    assert len([r for r in rows(host, "revoked") if r["agent"] == agent.id]) == 1


async def exercise(host):
    holder = await project(host, "holder")
    tenant = await project(host, "tenant")
    spec = dict(host.profile, warm="required", lease_s=300)
    await holder.prewarm(count=1, **host.profile)
    survivor = await holder.spawn("survivor", **spec)
    stream = await survivor.exec(["cat"], timeout_s=300)
    await echo(stream, "start")
    await interrupt_preparation(host, stream, tenant)

    identities = set()
    for stage, interrupt in (("draining", interrupt_drain), ("resetting", interrupt_restore)):
        await tenant.prewarm(count=1, **host.profile)
        agent = await tenant.spawn(stage, **spec)
        slot = rows(host, "bind")[-1]["slot"]
        ((identity, _),) = await isolation([agent], True)
        assert identity not in identities
        identities.add(identity)
        await interrupt(host, agent, slot)
        await recover(host, stream, slot, stage, still_charged=stage == "draining")
        assert host.pool_status()["reset_blocked"] == (stage == "resetting")
        await agent.stop(request_id="close")
        receipt = await tenant.wait_reclaimed(agent.batch_id)
        assert (receipt.destroyed, receipt.reset_verified) == (1, 0)
        await expect("StaleLease", agent.exec(["id"]))
        assert (await tenant.stats())["usage"]["reserved_bytes"] == 0

    await stream.close_stdin()
    assert (await stream.collect()).code == 0
    operator(host, "pool-drain")
    await survivor.stop()
    assert (await holder.wait_reclaimed(survivor.batch_id)).destroyed == 1
    totals = {group.id: (await group.stats())["usage"]["cpu_us"] for group in (holder, tenant)}
    await holder.delete()
    await tenant.delete()
    report = host.inspect()
    assert report["ledger"] == "ok" and report["created"] == report["destroyed"] == 4
    assert host.verify_history(report, empty=True)["reset_blocked"]
    assert report["slots"] == report["reset_verified"] == report["reserved_mib"] == 0
    assert len(rows(host, "quarantine")) == 3 and len(rows(host, "revoked")) == 3
    if (await host.client("holder").info())["enforced"]:
        verify_cpu(host, totals, host.audit(), reservations=4)


if __name__ == "__main__":
    with Host(options(), slots=2, pool=True) as host:
        asyncio.run(exercise(host))
