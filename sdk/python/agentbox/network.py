"""Opt-in loopback port publishing for a trusted local workstation."""

import asyncio
from contextlib import asynccontextmanager

from .transport import AgentBoxError, close


async def _copy(reader, writer):
    while data := await reader.read(16384):
        writer.write(data)
        await writer.drain()
    writer.write_eof()


async def _relay(agent, port, local_in, local_out):
    remote_out = None
    try:
        remote_in, remote_out = await agent.open_port(port)
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(_copy(local_in, remote_out))
            tasks.create_task(_copy(remote_in, local_out))
    except* (AgentBoxError, OSError, TimeoutError):
        pass
    finally:
        local_out.close()
        if remote_out:
            await close(remote_out)


@asynccontextmanager
async def publish(agent, port: int, *, local_port: int = 0):
    """Expose a guest port to other processes on this SDK host until exit or revocation."""
    if type(port) is not int or port not in (await agent.network_info())["ingress"]:
        raise AgentBoxError("PermissionDenied", "port not granted")
    if type(local_port) is not int or not 0 <= local_port <= 65535:
        raise ValueError("invalid local port")
    clients = set()

    def accept(reader, writer):
        if len(clients) >= 16:
            writer.close()
            return
        client = asyncio.create_task(_relay(agent, port, reader, writer))
        clients.add(client)
        client.add_done_callback(clients.discard)

    listener = await asyncio.start_server(accept, "127.0.0.1", local_port, backlog=16)

    async def check():
        try:
            while True:
                await asyncio.sleep(0.25)
                async with asyncio.timeout(2):
                    await agent.network_info()
        except (AgentBoxError, OSError, TimeoutError):
            listener.close()

    monitor = asyncio.create_task(check())
    try:
        yield listener.sockets[0].getsockname()[1]
    finally:
        listener.close()
        monitor.cancel()
        for task in clients:
            task.cancel()
        await asyncio.gather(monitor, *clients, return_exceptions=True)
        await listener.wait_closed()
