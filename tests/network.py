"""W6. Exercise live, lease-bound networking with private local test services only."""

import asyncio
import json

from harness import Group, Host, options
from jobs import until
from lifecycle import expect, project, rows
from policies import operator

SERVICE = """
import asyncio
async def echo(r,w):
    try:
        while block:=await r.read(4096):
            w.write(block)
            await w.drain()
    finally:
        w.close()
async def main():
    async with await asyncio.start_server(echo, '127.0.0.1', 8080) as server:
        print('serving',flush=True)
        await server.serve_forever()
asyncio.run(main())
"""

EGRESS = """
import socket
with socket.create_connection(("mirror.test", 8090), timeout=5) as s:
    s.sendall(b'local-data')
    s.shutdown(socket.SHUT_WR)
    assert s.makefile("rb").read() == b'fixture:local-data'
try:
    socket.create_connection(('127.0.0.1',8091),timeout=2)
except OSError:
    print("selective")
else:
    raise AssertionError("unexpected listener")
"""

OFFLINE = """
import socket
try:
    socket.create_connection(("127.0.0.1",8090),timeout=1)
except OSError:
    print("offline")
"""


def configure(host):
    spec = dict(image=host.digest, network="fixtures")
    path = host.root / "profiles.json"
    endpoint = host.root.resolve() / "fixture.sock"
    route = dict(host="mirror.test", port=8090, socket=str(endpoint))
    network = dict(name="fixtures", egress=[route], ingress=[8080, 8081])
    policy = dict(
        image_dir=str(host.image_dir.resolve()),
        image_digest=host.digest,
        vcpus=1,
        guest_memory_mib=512,
        slot_memory_mib=768,
        network=network,
    )
    path.write_text(json.dumps([policy]))
    host.args += ["--profiles-file", path]
    return spec, endpoint


async def exchange(pair, data, *, eof=True):
    reader, writer = pair
    writer.write(data)
    await writer.drain()
    if eof:
        writer.write_eof()
    assert await reader.readexactly(len(data)) == data
    if eof:
        assert not await reader.read()
        writer.close()
        await writer.wait_closed()


async def check(host, spec, received):
    client = host.provision("alice", networks=["fixtures"])
    restricted = host.provision("second", principal="alice")
    alternate = host.provision("third", principal="alice", networks=["fixtures"])
    group = await Group.create(client=client, name="project", cpu=2, memory=1536)
    blocked = await Group.open(group.id, client=restricted)
    assert len((await restricted.info())["profiles"]) == 1
    info = await client.info()
    assert len(info["profiles"]) == 2 and str(host.root) not in json.dumps(info)
    await expect("PermissionDenied", blocked.spawn("wrong", **spec))
    await expect("IsolationUnavailable", group.spawn("pooled", reuse="global", **spec))
    await expect("InvalidInput", group.open_session("parked", **spec))
    assert not rows(host, "reserve")
    agent = await group.spawn("online", **spec)
    assert (await agent.network_info()) == info["profiles"][1]["routes"]
    other = await blocked.agent(agent.id)
    await expect("PermissionDenied", other.run(["true"]))
    await expect("PermissionDenied", other.start(["true"]))
    await expect("PermissionDenied", other.open_port(8080))
    await expect("PermissionDenied", agent.open_port(8090))
    await expect("PortClosed", agent.open_port(8081))
    result = await agent.run(["python3", "-c", EGRESS])
    assert result.code == 0 and result.stdout == b"selective\n", result
    assert received == [b"local-data"]
    print("PASS  named egress, no unauthorized listener or token, no network in warm slots")

    service = await agent.start(["python3", "-c", SERVICE], service=True)
    await until(service, b"serving")
    duplicate = await (await Group.open(group.id, client=alternate)).agent(agent.id)
    await expect("PermissionDenied", duplicate.open_port(8080))
    live = await agent.open_port(8080, request_id="one")
    await expect("OutcomeUnknown", agent.open_port(8080, request_id="one"))
    await exchange(live, b"before", eof=False)
    host.crash()
    await exchange(live, b"during", eof=False)
    host.start()
    await exchange(live, b"after", eof=False)
    payload = bytes(range(256)) * 1024
    pairs = await asyncio.gather(*(agent.open_port(8080) for _ in range(4)))
    await asyncio.gather(*(exchange(pair, payload) for pair in pairs))
    print(
        "PASS  raw duplex streams, concurrent binary transfer, half-close and live daemon restart"
    )
    async with agent.forward_port(8080) as port:
        await exchange(await asyncio.open_connection("127.0.0.1", port), b"loopback")
        await agent.stop()
        await group.wait_reclaimed(agent.batch_id)
        assert not await live[0].read()
        live[1].close()
        await expect("StaleLease", agent.open_port(8080))
        async with asyncio.timeout(5):
            while True:
                try:
                    _, writer = await asyncio.open_connection("127.0.0.1", port)
                except ConnectionRefusedError:
                    break
                writer.close()
                await asyncio.sleep(0.05)
    new = await project(host, "bob")
    async with new.lease("offline", image=host.digest) as fresh:
        await expect("PermissionDenied", fresh.open_port(8080))
        assert (await fresh.network_info())["name"] == "none"
        assert (await fresh.run(["python3", "-c", OFFLINE])).stdout == b"offline\n"
    assert len(received) == 1 and not rows(host, "quarantine")
    await group.delete()
    await new.delete()
    host.verify_history(host.inspect())
    print("PASS  automatic port shutdown, offline next tenant and accounting replay")


async def revoke(host, spec, ready, closed):
    owner = host.provision("deployer", networks=["fixtures"])
    backup = host.provision("manager", principal="deployer")
    group = await Group.create(client=owner, name="revoke", cpu=1, memory=768)
    manager = await Group.open(group.id, client=backup)
    agent = await group.spawn("live", **spec)
    await until(await agent.start(["python3", "-c", SERVICE], service=True), b"serving")
    channel = await agent.open_port(8080)
    await exchange(channel, b"hi", eof=False)
    held = await agent.exec(
        [
            "python3",
            "-c",
            """
import socket
s=socket.create_connection(("mirror.test",8090))
s.sendall(b'hold')
s.recv(1024)
""",
        ]
    )
    await asyncio.wait_for(ready.wait(), 5)
    host.crash()
    try:
        operator(host, "revoke", "--token-file", host.root / "deployer")
        async with asyncio.timeout(5):
            assert not await channel[0].read()
            await closed.wait()
            await expect("OutcomeUnknown", held.wait())
    finally:
        channel[1].close()
        await asyncio.to_thread(host.start)
    await expect("PermissionDenied", group.stats())
    report = await manager.wait_reclaimed(agent.batch_id)
    assert report.destroyed == 1 and not await manager.agents()
    await manager.delete()
    host.verify_history(host.inspect(), empty=True)
    print("PASS  offline credential revocation closes in-flight traffic in both directions")


async def exercise(args):
    host = Host(args, slots=2, pool=False)
    spec, endpoint = configure(host)
    received = []
    ready, closed = asyncio.Event(), asyncio.Event()

    async def service(reader, writer):
        prefix = await reader.readexactly(4)
        if prefix == b"hold":
            ready.set()
            if not await reader.read():
                closed.set()
            writer.close()
            return
        content = prefix + await reader.read()
        received.append(content)
        writer.write(b"fixture:" + content)
        await writer.drain()
        writer.close()

    async with await asyncio.start_unix_server(service, endpoint), asyncio.timeout(105):
        with host:
            await check(host, spec, received)
            if args.cgroup_root:
                await revoke(host, spec, ready, closed)


if __name__ == "__main__":
    asyncio.run(exercise(options()))
