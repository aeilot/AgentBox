"""Small, separately deployed mTLS service for approved Groups and offline commands."""

import argparse
import asyncio
import base64
import ipaddress
import json
import os
import re
import signal
import ssl
from contextlib import asynccontextmanager
from pathlib import Path
from uuid import uuid4

from .group import Group, _context
from .remote import ALPN, MAX_STDIN, tls_context
from .transport import MAX_CHUNK, MAX_FRAME, AgentBoxError, Client, close, encode_frame


def invalid():
    return AgentBoxError("InvalidInput", "invalid gateway request")


def unique(fields):
    result = dict(fields)
    if len(result) != len(fields):
        raise invalid()
    return result


async def _read(reader):
    try:
        line = await reader.readline()
        if not line or len(line) > MAX_FRAME + 1 or not line.endswith(b"\n"):
            raise invalid()
        message = json.loads(line, object_pairs_hook=unique)
        if not isinstance(message, dict):
            raise invalid()
        return message
    except (ValueError, RecursionError) as exc:
        raise invalid() from exc


async def _send(writer, message):
    writer.write(encode_frame(message))
    await asyncio.wait_for(writer.drain(), 5)


def command(message, groups):
    if (
        set(message) != {"v", "command"}
        or type(message["v"]) is not int
        or message["v"] != 1
        or not isinstance(message["command"], dict)
    ):
        raise invalid()
    cmd = message["command"]
    if cmd == {"op": "groups"}:
        return None
    if set(cmd) != {"op", "group", "argv", "context", "timeout_s"} or cmd["op"] != "exec":
        raise invalid()
    if not isinstance(cmd["group"], str) or cmd["group"] not in groups:
        raise AgentBoxError("PermissionDenied", "access denied")
    argv = cmd["argv"]
    context = cmd["context"]
    if (
        type(cmd["timeout_s"]) is not int
        or not 1 <= cmd["timeout_s"] <= 300
        or not isinstance(argv, list)
        or not 1 <= len(argv) <= 256
        or not argv[0]
        or not all(isinstance(arg, str) and "\0" not in arg for arg in argv)
        or not isinstance(context, dict)
        or set(context) - {"cwd", "env"}
    ):
        raise invalid()
    try:
        checked = _context(argv, context.get("cwd"), context.get("env"))
        if checked != context or len(encode_frame([argv, checked])) > 65536:
            raise invalid()
    except (TypeError, ValueError) as exc:
        raise invalid() from exc
    return cmd


async def _input(reader, execution):
    sent = 0
    eof = False
    while True:
        msg = await _read(reader)
        if msg == {"op": "cancel"}:
            await execution.cancel()
            return
        if not eof and msg == {"op": "eof"}:
            await execution.close_stdin()
            eof = True
        elif not eof and set(msg) == {"op", "data"} and msg["op"] == "stdin":
            try:
                data = base64.b64decode(msg["data"], validate=True)
            except (TypeError, ValueError) as exc:
                raise invalid() from exc
            sent += len(data)
            if not 1 <= len(data) <= MAX_CHUNK or sent > MAX_STDIN:
                raise invalid()
            await execution.write(data)
        else:
            raise invalid()


async def _output(writer, channel, stream):
    async for block in stream:
        await _send(writer, dict(event=channel, data=base64.b64encode(block).decode("ascii")))


async def _stream(reader, writer, execution):
    # Only typed command I/O is forwarded. The caller never has direct access
    # to the local socket or the credentials used by the gateway.
    inbound = asyncio.create_task(_input(reader, execution))
    outbound = {
        asyncio.create_task(_output(writer, k, getattr(execution, k))) for k in ("stdout", "stderr")
    }
    active = {inbound, *outbound}
    try:
        while outbound & active:
            done, active = await asyncio.wait(active, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
        return await execution.wait()
    finally:
        for task in active:
            task.cancel()
        await asyncio.gather(inbound, *outbound, return_exceptions=True)


class Gateway:
    """One pinned client identity, one local principal, a fixed set of Group IDs."""

    def __init__(self, client: Client, *, groups, image, ca, cert, key, client_cert):
        self.client = client
        self.groups = frozenset(groups)
        if not 1 <= len(self.groups) <= 64 or not all(
            re.fullmatch("[0-9a-f]{32}", g) for g in self.groups
        ):
            raise ValueError("expected 1 to 64 approved Group IDs")
        if not re.fullmatch("sha256:[0-9a-f]{64}", image):
            raise ValueError("expected a pinned image digest")
        self.image = image
        self._context = tls_context(server=True, ca=ca, cert=cert, key=key)
        self._peer = ssl.PEM_cert_to_DER_cert(Path(client_cert).read_text(encoding="ascii"))
        self._active = set()
        self._closing = False

    async def _host(self):
        info = await self.client.info()
        if (
            info.get("enforced") is not True
            or info.get("dev") is not False
            or info.get("accel") != "kvm"
            or info.get("image") != self.image
        ):
            raise AgentBoxError(
                "IsolationUnavailable", "gateway requires its pinned enforced KVM host"
            )

    async def _handle(self, reader, writer):
        streaming = False
        try:
            tls = writer.get_extra_info("ssl_object")
            if (
                not tls
                or tls.selected_alpn_protocol() != ALPN
                or tls.getpeercert(binary_form=True) != self._peer
            ):
                raise AgentBoxError("PermissionDenied", "access denied")
            request = command(await asyncio.wait_for(_read(reader), 5), self.groups)
            await self._host()
            if request is None:
                visible = [g for g in await self.client.groups() if g["id"] in self.groups]
                await _send(writer, dict(ok=dict(groups=visible)))
                return
            group = await Group.open(request["group"], client=self.client)
            seconds = request["timeout_s"]
            async with group.lease(
                "remote-" + uuid4().hex,
                image=self.image,
                reuse="none",
                network="none",
                lease_s=seconds + 30,
                timeout_s=30,
            ) as agent:
                execution = await agent.exec(
                    request["argv"], timeout_s=seconds, **request["context"]
                )
                await _send(writer, dict(ok=dict(execution=execution.id)))
                streaming = True
                async with asyncio.timeout(seconds + 10):
                    code = await _stream(reader, writer, execution)
            # Successful terminal status includes confirmed reclamation.
            await _send(writer, dict(event="exit", code=code))
        except (OSError, TimeoutError, AgentBoxError) as exc:
            code = exc.code if isinstance(exc, AgentBoxError) else "OutcomeUnknown"
            reply = dict(error=dict(code=code, message="gateway request failed"))
            if streaming:
                reply["event"] = "failed"
            try:
                await _send(writer, reply)
            except (OSError, TimeoutError):
                pass
        finally:
            await close(writer)

    def _accept(self, reader, writer):
        if self._closing or len(self._active) >= 4:
            writer.close()
            return
        task = asyncio.create_task(self._handle(reader, writer))
        self._active.add(task)
        task.add_done_callback(self._active.discard)

    @asynccontextmanager
    async def listen(self, host="127.0.0.1", port=0):
        addr = ipaddress.ip_address(host)
        if not addr.is_private or addr.is_unspecified or addr.is_multicast:
            raise ValueError("use a specific private or loopback address")
        if self._closing:
            raise RuntimeError("gateway already stopped")
        await self._host()
        listener = await asyncio.start_server(
            self._accept,
            host,
            port,
            ssl=self._context,
            ssl_handshake_timeout=5,
            ssl_shutdown_timeout=2,
            limit=MAX_FRAME,
            backlog=16,
        )
        try:
            yield listener.sockets[0].getsockname()[1]
        finally:
            self._closing = True
            listener.close()
            for task in self._active:
                task.cancel()
            await asyncio.gather(*self._active, return_exceptions=True)
            await listener.wait_closed()


async def serve(args):
    if os.geteuid() == 0:
        raise ValueError("use a dedicated unprivileged SDK client account")
    gateway = Gateway(
        Client.from_env(),
        groups=args.group,
        image=args.image,
        ca=args.ca,
        cert=args.cert,
        key=args.key,
        client_cert=args.client_cert,
    )
    stop = asyncio.Event()
    asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, stop.set)
    async with gateway.listen(args.bind, args.port) as port:
        print(json.dumps({"address": args.bind, "port": port}), flush=True)
        await stop.wait()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bind", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8443)
    parser.add_argument("--group", action="append", required=True)
    parser.add_argument("--image", required=True)
    for flag in ("ca", "cert", "key", "client-cert"):
        parser.add_argument("--" + flag, type=Path, required=True)
    asyncio.run(serve(parser.parse_args()))


if __name__ == "__main__":
    main()
