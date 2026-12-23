"""Opt-in interactive jobs. Handles only carry a cursor and optional input ownership."""

from __future__ import annotations

import asyncio
import base64
from dataclasses import dataclass
from typing import TYPE_CHECKING

from .transport import MAX_CHUNK, MAX_OUTPUT, AgentBoxError, Completed

if TYPE_CHECKING:
    from .group import Agent


@dataclass(frozen=True)
class OutputFrame:
    seq: int
    channel: str
    data: bytes


@dataclass(frozen=True)
class OutputPage:
    events: tuple[OutputFrame, ...]
    cursor: int
    lost: tuple[int, int] | None
    done: bool
    code: int | None
    error: AgentBoxError | None


class Job:
    """Read from anywhere in the retained window. Only the current writer can control the job."""

    def __init__(self, agent: Agent, details: dict, cursor: int = 0):
        self.agent = agent
        self.id = details["execution"]
        self.terminal = details["terminal"]
        self.service = details["service"]
        self.cursor = cursor
        self._writer = details.get("writer")
        self._sequence = details.get("sequence", 0)
        self._lock = asyncio.Lock()
        self._reader = asyncio.Lock()

    async def read(self) -> OutputPage:
        """Return a page immediately. A lost range includes its start and excludes its end."""
        async with self._reader:
            result = await self.agent._job("read", execution=self.id, cursor=self.cursor)
            gap = result.get("lost")
            lost = (gap["from"], gap["to"]) if gap else None
            seq = lost[1] if lost else self.cursor
            frames = []
            for event in result["events"]:
                if event["seq"] != seq or event["channel"] not in {"stdout", "stderr"}:
                    raise AgentBoxError("InvalidData", "invalid command output sequence")
                frames.append(
                    OutputFrame(
                        seq, event["channel"], base64.b64decode(event["data"], validate=True)
                    )
                )
                seq += 1
            if seq != result["next"] or seq > result["end"]:
                raise AgentBoxError("InvalidData", "invalid output cursor")
            self.cursor = seq
            done = not result["running"] and seq == result["end"]
            error = AgentBoxError(**result["error"]) if done and result["error"] else None
            return OutputPage(
                tuple(frames), seq, lost, done, result["code"] if done else None, error
            )

    async def pages(self):
        """Yield nonempty pages and the final status. Cancellation only stops this reader."""
        while True:
            page = await self.read()
            if page.events or page.lost or page.done:
                yield page
            if page.done:
                return
            if not page.events:
                await asyncio.sleep(0.03)

    async def _finish(self, stdout, stderr):
        async for page in self.pages():
            if page.lost and stdout is not None:
                raise AgentBoxError("OutputGap", f"missing frames [{page.lost[0]}, {page.lost[1]})")
            if stdout is not None:
                for frame in page.events:
                    (stdout if frame.channel == "stdout" else stderr).extend(frame.data)
                if len(stdout) + len(stderr) > MAX_OUTPUT:
                    raise AgentBoxError("OutputLimit", "aggregate job output exceeded 64 MiB")
            if page.error:
                raise page.error
            if page.done:
                return page.code
        raise AgentBoxError("OutcomeUnknown", "missing job status")

    async def wait(self) -> int:
        """Discard remaining output and return the exit status."""
        return await self._finish(None, None)

    async def collect(self) -> Completed:
        """Collect remaining output. Fail on a gap even if the command exited successfully."""
        out, err = bytearray(), bytearray()
        code = await self._finish(out, err)
        return Completed(code, bytes(out), bytes(err))

    async def _input(self, op, **values):
        if self._writer is None:
            raise AgentBoxError("InputConflict", "attach with take_input=True to control this job")
        while True:
            try:
                reply = await self.agent._job(
                    "input",
                    execution=self.id,
                    writer=self._writer,
                    sequence=self._sequence,
                    input=dict(op=op, **values),
                )
            except AgentBoxError as exc:
                if exc.code != "Busy":
                    raise
                await asyncio.sleep(0.03)
            else:
                self._sequence = reply["next"]
                return

    async def write(self, data: bytes):
        async with self._lock:
            for pos in range(0, len(data), MAX_CHUNK):
                await self._input(
                    "stdin", data=base64.b64encode(data[pos : pos + MAX_CHUNK]).decode()
                )

    async def close_stdin(self):
        async with self._lock:
            await self._input("eof")

    async def send_signal(self, number: int):
        async with self._lock:
            await self._input("signal", number=number)

    async def resize(self, rows: int, cols: int):
        async with self._lock:
            await self._input("resize", rows=rows, cols=cols)

    async def cancel(self) -> int:
        async with self._lock:
            try:
                await self._input("cancel")
            except AgentBoxError as exc:
                if exc.code != "JobFinished":
                    raise
        return await self.wait()
