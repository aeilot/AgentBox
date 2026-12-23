"""W7. Reattach by output cursor, rotate stdin ownership, operate a real PTY."""

import asyncio
import json
import subprocess
import sys

from faults import eventually
from harness import Group, Host, options
from lifecycle import expect, project, rows


async def until(job, needle):
    received = bytearray()
    async with asyncio.timeout(15):
        async for page in job.pages():
            assert not page.lost and not page.error
            for frame in page.events:
                received.extend(frame.data)
            if needle in received:
                return bytes(received)
    raise AssertionError((needle, received))


async def foreground(host, group, agent):
    # Launch from a different Python process. Its sockets disappear immediately.
    program = """
import asyncio,sys
from agentbox import Group
async def main():
    group=await Group.open(sys.argv[1])
    agent=await group.agent(sys.argv[2])
    job=await agent.start(["sh","-c",'echo once >> count; echo ready; read line; echo "$line"; echo error >&2; exit 17'],request_id="cmd")
    print(job.id)
asyncio.run(main())
"""
    launch = await asyncio.to_thread(
        subprocess.run,
        [sys.executable, "-c", program, group.id, agent.id],
        env=host.env("operator"),
        capture_output=True,
        timeout=25,
    )
    assert launch.returncode == 0, launch.stderr
    execution = launch.stdout.decode().strip()
    reader = await agent.attach(execution)
    assert await until(reader, b"ready\n") == b"ready\n"
    await expect("InputConflict", reader.write(b"read-only\n"))
    await expect("Busy", agent.run(["true"]))
    await expect("Busy", agent.park())
    writer = await agent.attach(execution, take_input=True, cursor=reader.cursor)
    # Exercise recovery of a live command with stable inventory. An unrelated
    # refill interrupted in 'preparing' must be quarantined (interruptions.py).
    await eventually(lambda: host.pool_status()["states"] == {"ready": 1})
    host.crash()
    host.start()
    new_group = await Group.open(group.id, client=host.client("operator"))
    handle = await new_group.agent(agent.id)
    new = await handle.attach(execution, cursor=reader.cursor, take_input=True)
    await expect("InputConflict", writer.write(b"old\n"))
    await new.write(b"resumed\n")
    result = await new.collect()
    assert (result.code, result.stdout, result.stderr) == (17, b"resumed\n", b"error\n"), result
    replay = await (await agent.attach(execution)).collect()
    assert replay.stdout == b"ready\nresumed\n" and replay.stderr == b"error\n"
    assert (await agent.run(["cat", "count"])).stdout == b"once\n"
    assert sum(row["execution"] == execution for row in rows(host, "exec")) == 1
    await expect("InvalidInput", agent.attach(execution, cursor=9999))
    print("PASS  separate client, live daemon restart, frame cursor, input transfer, no replay")


async def pty(agent):
    code = """
import os,signal,sys
assert all(os.isatty(i) for i in range(3))
def show(*args):
    print('size',*os.get_terminal_size(0),flush=True)
signal.signal(signal.SIGWINCH,show)
signal.signal(signal.SIGINT,lambda *_:print("interrupted",flush=True))
show()
print('value',input(),flush=True)
sys.exit(23)
"""
    job = await agent.start(["python3", "-c", code], terminal=(25, 86))
    assert b"size 86 25\r\n" in await until(job, b"size 86 25")
    await expect("InvalidInput", job.resize(0, 12))
    await job.resize(32, 100)
    assert b"size 100 32" in await until(job, b"size 100 32")
    await job.send_signal(2)
    assert b"interrupted" in await until(job, b"interrupted")
    await job.write(b"hello\n")
    out = await job.collect()
    assert out.code == 23 and b"value hello\r\n" in out.stdout and not out.stderr, out
    print("PASS  controlling terminal, SIGWINCH, resize, signal, merged output and exit code")


async def service(agent):
    script = "sleep 60 & echo $! >/tmp/service-child; echo serving; wait"
    server = await agent.start(["sh", "-c", script], service=True)
    assert await until(server, b"serving") == b"serving\n"
    await expect("Busy", agent.start(["true"], service=True))
    await expect("InvalidInput", server.resize(80, 40))
    task = await agent.start(["sh", "-c", "sleep 50 & echo $! >/tmp/child; echo started; wait"])
    await until(task, b"started")
    assert await task.cancel() == -9
    check = await agent.run(
        [
            "sh",
            "-c",
            'test ! -d "/proc/$(cat /tmp/child)" && test -d "/proc/$(cat /tmp/service-child)"',
        ]
    )
    assert check.code == 0, check
    assert (await agent.run(["true"])).code == 0
    await server.send_signal(15)
    assert await server.wait() == -15
    assert (await agent.run(["sh", "-c", 'test ! -d "/proc/$(cat /tmp/service-child)"'])).code == 0
    print("PASS  independent service, foreground cancellation and detached child cleanup")


async def limits(agent):
    err = await agent.start(["true"], cwd="/workspace/absent")
    await expect("InvalidInput", err.collect())
    expired = await agent.start(["sleep", "20"], timeout_s=1)
    assert await expired.wait() == -9
    block = b"a\x00\xff" * 10000
    binary = await agent.start(["cat"], request_id="binary")
    assert (await agent.start(["cat"], request_id="binary")).id == binary.id
    await binary.write(block)
    await binary.close_stdin()
    assert (await binary.collect()).stdout == block
    await expect("JobGone", agent.attach(expired.id))
    flood = await agent.start(["python3", "-c", "import sys;sys.stdout.buffer.write(b'x'*(2<<20))"])
    async with asyncio.timeout(35):
        while any(j["running"] for j in await agent.jobs()):  # noqa: ASYNC110 - poll the external shim
            await asyncio.sleep(0.05)
    page = await flood.read()
    assert page.lost and page.lost[0] == 0 and page.lost[1] == page.events[0].seq > 0
    assert page.cursor == page.events[-1].seq + 1
    await expect("OutputGap", (await agent.attach(flood.id)).collect())
    replay = await (await agent.attach(flood.id, cursor=page.lost[1])).collect()
    assert 0 < len(replay.stdout) <= 1 << 20 and replay.code == 0
    print("PASS  timeout, binary input, consumed start key, bounded history and exact loss report")


async def exercise(args):
    with Host(args, slots=2, pool=False, target=1) as host:
        group = await project(host, "operator")
        spec = dict(image=host.digest)
        session = await group.open_session("terminal", lease_s=240, **spec)
        agent = session.agent
        assert not await agent.jobs()
        await foreground(host, group, agent)
        await pty(agent)
        await service(agent)
        await limits(agent)
        await session.park()
        await expect("StaleLease", agent.jobs())
        again = await group.open_session("terminal", require_existing=True, **spec)
        assert again.resumed and not await again.agent.jobs()
        await again.stop()
        await group.wait_reclaimed(agent.batch_id)
        async with group.lease("single", reuse="fresh", warm="required", **spec) as single:
            await expect("IsolationUnavailable", single.start(["true"]))
        live = await group.spawn("last", **spec)
        job = await live.start(["sleep", "100"], service=True)
        await live.stop()
        await group.wait_reclaimed(live.batch_id)
        await expect("StaleLease", job.read())
        incidents = rows(host, "quarantine")
        assert not incidents, incidents
        await group.delete()
        assert "service-child" not in json.dumps(host.audit())
        host.verify_history(host.inspect())
        print("PASS  no job history on handoff, pooled rejection and revoked service termination")


if __name__ == "__main__":
    asyncio.run(exercise(options()))
