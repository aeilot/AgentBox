"""Versioned Unix socket transport. A response identifies exactly one request."""

import asyncio
import base64
import json
import os
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

MAX_FRAME = 256 * 1024
MAX_CHUNK = 16 * 1024
MAX_OUTPUT = 64 * 1024 * 1024


class AgentBoxError(Exception):
    """The stable error code is shared with the Rust SDK."""

    def __init__(self, code: str, message: str):
        self.code = code
        self.message = message
        super().__init__(f"{code}: {message}")


def request_key(key: str | None) -> str:
    return uuid4().hex if key is None else key


def require_capability(info: dict, name: str) -> None:
    capabilities = info.get("capabilities")
    version = capabilities.get(name) if isinstance(capabilities, dict) else None
    if type(version) is not int or version != 1:
        raise AgentBoxError("Unsupported", f"host does not support {name} version 1")


def encode_frame(message: dict) -> bytes:
    data = json.dumps(message, separators=(",", ":"), allow_nan=False, ensure_ascii=False).encode()
    if len(data) > MAX_FRAME:
        raise AgentBoxError("InvalidInput", "frame too large")
    return data + b"\n"


async def receive(reader: asyncio.StreamReader) -> dict:
    try:
        frame = await reader.readline()
        if not frame.endswith(b"\n") or len(frame) > MAX_FRAME + 1:
            raise ValueError
        value = json.loads(frame)
        if not isinstance(value, dict):
            raise ValueError
        return value
    except (OSError, ValueError, RecursionError) as exc:
        raise AgentBoxError("OutcomeUnknown", "missing or invalid frame") from exc


async def response(reader: asyncio.StreamReader) -> dict:
    reply = await receive(reader)
    if set(reply) == {"error"}:
        raise AgentBoxError(**reply["error"])
    if set(reply) != {"ok"} or not isinstance(reply["ok"], dict):
        raise AgentBoxError("OutcomeUnknown", "invalid response")
    return reply["ok"]


async def close(writer: asyncio.StreamWriter) -> None:
    writer.close()
    try:
        await asyncio.wait_for(writer.wait_closed(), 2)
    except (TimeoutError, OSError):
        writer.transport.abort()


class Output:
    """Single-reader binary stream. The combined command output limit also bounds this buffer."""

    def __init__(self):
        self._data = bytearray()
        self._done = False
        self._error = None
        self._changed = asyncio.Event()

    def _append(self, data: bytes):
        self._data.extend(data)
        self._changed.set()

    def _finish(self, error: AgentBoxError | None):
        self._done = True
        self._error = error
        self._changed.set()

    async def read(self, size: int = -1) -> bytes:
        if size == 0:
            return b""
        while not self._done and (size < 0 or not self._data):
            self._changed.clear()
            await self._changed.wait()
        if self._error and (not self._data or size < 0):
            raise self._error
        if size < 0:
            size = len(self._data)
        data = bytes(self._data[:size])
        del self._data[:size]
        return data

    def __aiter__(self):
        return self

    async def __anext__(self) -> bytes:
        chunk = await self.read(MAX_CHUNK)
        if not chunk:
            raise StopAsyncIteration
        return chunk


@dataclass(frozen=True)
class Completed:
    code: int
    stdout: bytes
    stderr: bytes


class Execution:
    """Stream one command. Cancelling a wait does not implicitly re-execute or stop it."""

    def __init__(self, execution_id, reader, writer):
        self.id = execution_id
        self.stdout, self.stderr = Output(), Output()
        self._writer = writer
        self._lock = asyncio.Lock()
        self._eof = False
        self._error = None
        self._task = asyncio.create_task(self._pump(reader))

    async def _pump(self, reader) -> int:
        total = 0
        try:
            while True:
                msg = await receive(reader)
                kind = msg["event"]
                if kind == "exit" and type(msg["code"]) is int:
                    return msg["code"]
                if kind == "failed":
                    raise AgentBoxError(**msg["error"])
                if kind not in ("stdout", "stderr"):
                    raise ValueError("unknown event")
                data = base64.b64decode(msg["data"], validate=True)
                total += len(data)
                if len(data) > MAX_CHUNK or total > MAX_OUTPUT:
                    raise AgentBoxError("OutputLimit", "command output too large")
                stream = self.stdout if kind == "stdout" else self.stderr
                stream._append(data)
        except AgentBoxError as exc:
            self._error = exc
        except (TypeError, ValueError, KeyError, OSError) as exc:
            self._error = AgentBoxError("OutcomeUnknown", f"malformed event ({type(exc).__name__})")
        finally:
            self.stdout._finish(self._error)
            self.stderr._finish(self._error)
            await close(self._writer)
        return -1

    async def _send(self, op: str, **values) -> None:
        if self._writer.is_closing():
            raise AgentBoxError("StaleLease", "command stream closed")
        try:
            self._writer.write(encode_frame(dict(op=op, **values)))
            await asyncio.wait_for(self._writer.drain(), 10)
        except (OSError, TimeoutError) as exc:
            # A concurrent terminal event is definitive. In particular, a
            # failed EOF or cancel must not hide a known command rejection.
            try:
                await asyncio.wait_for(self.wait(), timeout=1)
            except TimeoutError:
                pass
            else:
                if op in {"eof", "cancel"}:
                    return
            raise AgentBoxError("OutcomeUnknown", "command write failed") from exc

    async def write(self, data: bytes) -> None:
        async with self._lock:
            if self._eof:
                raise AgentBoxError("InvalidInput", "stdin is already closed")
            for start in range(0, len(data), MAX_CHUNK):
                chunk = data[start : start + MAX_CHUNK]
                await self._send("stdin", data=base64.b64encode(chunk).decode("ascii"))

    async def close_stdin(self) -> None:
        async with self._lock:
            if not self._eof and not self._writer.is_closing():
                await self._send("eof")
            self._eof = True

    def disconnect(self) -> None:
        """Close the client channel. Use cancel() when a confirmed stop is needed."""
        self._writer.close()

    async def wait(self) -> int:
        code = await asyncio.shield(self._task)
        if self._error:
            raise self._error
        return code

    async def cancel(self) -> int:
        if not self._writer.is_closing():
            await self._send("cancel")
        return await self.wait()

    async def collect(self) -> Completed:
        return Completed(await self.wait(), await self.stdout.read(), await self.stderr.read())


class Client:
    def __init__(self, socket: str | Path, token: str):
        self.socket = str(socket)
        self._token = token

    @classmethod
    def from_env(cls):
        return cls(
            os.environ["AGENTBOX_SOCKET"],
            Path(os.environ["AGENTBOX_TOKEN_FILE"]).read_text().strip(),
        )

    async def _begin(self, command: dict, request_id: str | None):
        data = encode_frame(dict(v=1, token=self._token, id=request_id, command=command))
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_unix_connection(self.socket, limit=MAX_FRAME), 5
            )
        except (OSError, TimeoutError) as exc:
            raise AgentBoxError("Unavailable", "cannot connect to agentboxd") from exc
        try:
            async with asyncio.timeout(max(30, command.get("timeout_s", 0) + 10)):
                writer.write(data)
                await writer.drain()
                return await response(reader), reader, writer
        except (OSError, TimeoutError) as exc:
            await close(writer)
            raise AgentBoxError("OutcomeUnknown", "transport interrupted") from exc
        except BaseException:
            await close(writer)
            raise

    async def request(self, op: str, *, request_id: str | None = None, **args) -> dict:
        if op in {"exec", "connect_port", "import_workspace"} or (
            op == "volume" and args.get("action", {}).get("kind") == "publish"
        ):
            raise ValueError("use the streaming SDK method for this operation")
        result, _, writer = await self._begin(dict(op=op, **args), request_key(request_id))
        await close(writer)
        return result

    async def info(self) -> dict:
        return await self.request("info")

    async def groups(self) -> list[dict]:
        return (await self.request("groups"))["groups"]
