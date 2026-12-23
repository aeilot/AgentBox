"""Client for the scoped AgentBox execution gateway. No daemon token crosses TLS."""

import asyncio
import ssl
import stat
from collections.abc import Sequence
from pathlib import Path

from .group import _context
from .transport import (
    MAX_FRAME,
    AgentBoxError,
    Completed,
    Execution,
    close,
    encode_frame,
    response,
)

ALPN = "agentbox-exec/1"
MAX_STDIN = 16 << 20


def tls_context(*, server, ca, cert, key):
    info = Path(key).lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077:
        raise ValueError("the private key must be a private regular file")
    protocol = ssl.PROTOCOL_TLS_SERVER if server else ssl.PROTOCOL_TLS_CLIENT
    ctx = ssl.SSLContext(protocol)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_3
    ctx.verify_mode = ssl.CERT_REQUIRED
    ctx.load_verify_locations(cafile=ca)
    ctx.load_cert_chain(certfile=cert, keyfile=key)
    ctx.set_alpn_protocols([ALPN])
    if server:
        ctx.num_tickets = 0
    return ctx


class RemoteClient:
    """Each request uses a fresh verified TLS session. Execution is never retried."""

    def __init__(self, host: str, port: int, *, ca: str | Path, cert: str | Path, key: str | Path):
        self._host = host
        self._port = port
        self._tls = tls_context(server=False, ca=ca, cert=cert, key=key)

    async def _begin(self, command):
        frame = encode_frame(dict(v=1, command=command))
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(
                    self._host,
                    self._port,
                    ssl=self._tls,
                    server_hostname=self._host,
                    ssl_handshake_timeout=5,
                    ssl_shutdown_timeout=2,
                    limit=MAX_FRAME,
                ),
                10,
            )
        except (OSError, TimeoutError) as exc:
            raise AgentBoxError("Unavailable", "gateway connection failed") from exc
        try:
            if writer.get_extra_info("ssl_object").selected_alpn_protocol() != ALPN:
                raise AgentBoxError("Unavailable", "unexpected gateway protocol")
            async with asyncio.timeout(60):
                writer.write(frame)
                await writer.drain()
                return await response(reader), reader, writer
        except (OSError, TimeoutError) as exc:
            await close(writer)
            raise AgentBoxError("OutcomeUnknown", "gateway connection interrupted") from exc
        except BaseException:
            await close(writer)
            raise

    async def groups(self) -> list[dict]:
        reply, _, writer = await self._begin(dict(op="groups"))
        await close(writer)
        return reply["groups"]

    async def exec(
        self, group: str, argv: Sequence[str], *, cwd=None, env=None, timeout_s: int = 60
    ) -> Execution:
        context = _context(argv, cwd, env)
        request = dict(
            op="exec", group=group, argv=list(argv), context=context, timeout_s=timeout_s
        )
        reply, reader, writer = await self._begin(request)
        return Execution(reply["execution"], reader, writer)

    async def run(
        self, group: str, argv: Sequence[str], *, stdin: bytes = b"", **options
    ) -> Completed:
        if not isinstance(stdin, bytes) or len(stdin) > MAX_STDIN:
            raise ValueError("expected up to 16 MiB of stdin")
        execution = await self.exec(group, argv, **options)
        try:
            await execution.write(stdin)
            await execution.close_stdin()
            return await execution.collect()
        except BaseException:
            execution.disconnect()
            raise
