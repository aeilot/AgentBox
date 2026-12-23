"""Private lease network. Only loopback TCP and a separate virtio port.

The host selects every external endpoint. The guest sees aliases and port
numbers, with one bounded data packet in flight per direction per stream.
"""

import asyncio
import base64
import json
import os
from pathlib import Path

CHUNK = 16 * 1024
LIMIT = 16
IO = 5


class Wire:
    def __init__(self, fd):
        self.fd = fd
        self.pending = bytearray()
        self.lock = asyncio.Lock()
        self.started = False

    async def ready(self, write):
        loop = asyncio.get_running_loop()
        add = loop.add_writer if write else loop.add_reader
        remove = loop.remove_writer if write else loop.remove_reader
        future = loop.create_future()

        def wake():
            if not future.done():
                future.set_result(None)

        add(self.fd, wake)
        try:
            await future
        finally:
            remove(self.fd)

    async def receive(self):
        while b"\n" not in self.pending:
            try:
                data = os.read(self.fd, 8192)
            except BlockingIOError:
                await self.ready(False)
                continue
            if data:
                self.started = True
                self.pending.extend(data)
                if len(self.pending) > 65536:
                    raise ValueError("oversize network frame")
            elif self.started:
                raise EOFError
            else:
                # The VM is verified and paused before the shim activates it.
                await asyncio.sleep(0.02)
        line, _, self.pending = self.pending.partition(b"\n")
        return json.loads(line)

    async def send(self, op, **fields):
        data = memoryview(json.dumps(dict(op=op, **fields)).encode() + b"\n")
        async with asyncio.timeout(IO), self.lock:
            while data:
                try:
                    n = os.write(self.fd, data)
                except BlockingIOError:
                    await self.ready(True)
                    continue
                if not n:
                    raise EOFError
                data = data[n:]


class Flow:
    def __init__(self, wire, number):
        self.wire = wire
        self.number = number
        self.frames = asyncio.Queue(4)
        self.credit = asyncio.Event()
        self.credit.set()

    async def send(self, op, **fields):
        await self.wire.send(op, id=self.number, **fields)

    async def upload(self, reader):
        while True:
            await asyncio.wait_for(self.credit.wait(), 30)
            data = await reader.read(CHUNK)
            if not data:
                await self.send("eof")
                return
            self.credit.clear()
            await self.send("data", data=base64.b64encode(data).decode("ascii"))

    async def pump(self, reader, writer):
        sender = asyncio.create_task(self.upload(reader))
        try:
            while True:
                frame = await self.frames.get()
                if frame["op"] == "data":
                    data = base64.b64decode(frame["data"], validate=True)
                    if not 1 <= len(data) <= CHUNK:
                        raise ValueError("invalid data frame")
                    writer.write(data)
                    await asyncio.wait_for(writer.drain(), IO)
                    await self.send("ack")
                elif frame["op"] == "eof":
                    writer.write_eof()
                    await sender
                    return
                else:
                    raise ValueError("invalid stream frame")
        finally:
            sender.cancel()
            await asyncio.gather(sender, return_exceptions=True)


class Bridge:
    def __init__(self, wire, policy):
        self.wire = wire
        self.allowed = policy["ingress"]
        self.next_id = 1
        self.active = {}
        self.servers = []

    def start(self, number, port, stream=None):
        if len(self.active) >= LIMIT or number in self.active:
            return False
        flow = Flow(self.wire, number)
        task = asyncio.create_task(self.run(flow, port, stream))
        self.active[number] = flow, task

        def done(_):
            self.active.pop(number, None)
            if stream is not None:
                stream[1].close()

        task.add_done_callback(done)
        return True

    async def run(self, flow, port, stream):
        writer = None
        try:
            if stream is not None:
                reader, writer = stream
                await flow.send("open", port=port)
                frame = await asyncio.wait_for(flow.frames.get(), IO)
                if frame["op"] != "opened":
                    return
            else:
                reader, writer = await asyncio.wait_for(
                    asyncio.open_connection("127.0.0.1", port), IO
                )
                await flow.send("opened")
            await flow.pump(reader, writer)
        except (OSError, ValueError, TimeoutError):
            pass
        finally:
            if writer is not None:
                writer.close()
            await flow.send("close")

    def accept(self, reader, writer):
        port = writer.get_extra_info("sockname")[1]
        number = self.next_id
        self.next_id += 2
        if not self.start(number, port, (reader, writer)):
            writer.close()

    async def serve(self, policy):
        for route in policy["egress"]:
            self.servers.append(
                await asyncio.start_server(self.accept, "127.0.0.1", route["port"], backlog=16)
            )
        await self.wire.send("ready")
        high = 0
        while True:
            frame = await self.wire.receive()
            op = frame["op"]
            if op == "ping":
                await self.wire.send("pong")
                continue
            number = frame["id"]
            if op == "open":
                if number <= high or number % 2:
                    raise ValueError("invalid stream ID")
                high = number
                if frame["port"] not in self.allowed or not self.start(number, frame["port"]):
                    await self.wire.send("close", id=number)
            elif number in self.active:
                flow, task = self.active[number]
                if op == "close":
                    task.cancel()
                elif op == "ack":
                    flow.credit.set()
                else:
                    flow.frames.put_nowait(frame)


def configure(policy):
    # Finish privileged setup before accepting any application traffic.
    aliases = ["localhost", *(r["host"] for r in policy["egress"])]
    Path("/etc/hosts").write_text("127.0.0.1 " + " ".join(aliases) + "\n", encoding="ascii")
    os.setgroups([])
    os.setgid(65533)
    os.setuid(65533)


async def main():
    while True:
        try:
            fd = os.open("/dev/vport0p2", os.O_RDWR | os.O_CLOEXEC | os.O_NONBLOCK)
            break
        except FileNotFoundError:
            await asyncio.sleep(0.02)
    wire = Wire(fd)
    policy = await wire.receive()
    configure(policy)
    await Bridge(wire, policy).serve(policy)


if __name__ == "__main__":
    asyncio.run(main())
