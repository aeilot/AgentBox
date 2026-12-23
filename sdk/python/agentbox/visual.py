"""Explicit, private browser and X11 sessions on approved machine profiles."""

from __future__ import annotations

import asyncio
import struct
import zlib
from collections.abc import Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING

from .jobs import Job
from .transport import AgentBoxError, Completed

if TYPE_CHECKING:
    from .group import Agent


async def _check(group, role, image, network, vcpus, guest_memory):
    from .group import select_profile

    info = await group._client.info()
    selected = select_profile(info, image, vcpus, guest_memory, network)
    if selected.get("tools") != role:
        raise AgentBoxError("IsolationUnavailable", f"expected an approved {role} profile")
    return selected


async def _started(job, marker):
    tail = bytearray()
    try:
        async with asyncio.timeout(20):
            async for page in job.pages():
                if page.done or page.lost:
                    break
                for event in page.events:
                    tail.extend(event.data)
                    if marker in tail:
                        return
                    del tail[: -len(marker)]
    except TimeoutError as exc:
        raise AgentBoxError("ServiceUnavailable", "guest service startup timeout") from exc
    raise AgentBoxError("ServiceUnavailable", "guest service failed to start")


@dataclass(frozen=True)
class Browser:
    agent: Agent
    job: Job
    port: int

    @asynccontextmanager
    async def connect(self, playwright):
        """Connect Playwright over CDP on a trusted SDK host for this context only."""
        async with self.agent.forward_port(self.port) as local:
            browser = await playwright.chromium.connect_over_cdp(
                f"http://127.0.0.1:{local}", timeout=10000
            )
            try:
                yield browser
            finally:
                await browser.close()


@asynccontextmanager
async def browser(
    group,
    name: str,
    *,
    image: str,
    network: str,
    port: int = 9222,
    vcpus: int = 2,
    guest_memory=2048,
    lease_s: int = 180,
):
    profile = await _check(group, "browser", image, network, vcpus, guest_memory)
    if type(port) is not int or port not in profile["routes"]["ingress"]:
        raise AgentBoxError("PermissionDenied", "browser port not granted")
    async with group.lease(
        name, image=image, network=network, vcpus=vcpus, guest_memory=guest_memory, lease_s=lease_s
    ) as agent:
        job = await agent.start(
            [
                "chromium-headless-shell",
                "--user-data-dir=/workspace/browser",
                f"--remote-debugging-port={port}",
                "--remote-debugging-address=127.0.0.1",
                "--disable-background-networking",
                "--disable-gpu",
                "--disable-sync",
                "--no-first-run",
                "about:blank",
            ],
            service=True,
            timeout_s=lease_s,
        )
        await _started(job, f"DevTools listening on ws://127.0.0.1:{port}/".encode())
        yield Browser(agent, job, port)


def _png(block: bytes, width: int, height: int) -> bytes:
    """Convert this display's one fixed XWD layout to PNG. Ignore all window metadata."""

    def chunk(kind, payload):
        return (
            struct.pack("!I", len(payload))
            + kind
            + payload
            + struct.pack("!I", zlib.crc32(kind + payload))
        )

    if len(block) < 100 or not (320 <= width <= 1920 and 240 <= height <= 1080):
        raise AgentBoxError("InvalidData", "invalid capture size")
    header = struct.unpack_from("!25I", block)
    offset = header[0] + header[19] * 12
    if not (
        100 <= header[0] <= 4096
        and header[1:8] == (7, 2, 24, width, height, 0, 0)
        and header[11:17] == (32, width * 4, 4, 0xFF0000, 0xFF00, 0xFF)
        and header[19] <= 256
        and len(block) == offset + width * height * 4
    ):
        raise AgentBoxError("InvalidData", "unexpected display format")
    raw = bytearray()
    for y in range(height):
        start = offset + y * width * 4
        pixels = block[start : start + width * 4]
        row = bytearray(width * 3 + 1)
        row[1::3], row[2::3], row[3::3] = pixels[2::4], pixels[1::4], pixels[::4]
        raw.extend(row)
    ihdr = struct.pack("!IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", ihdr)
        + chunk(b"IDAT", zlib.compress(raw))
        + chunk(b"IEND", b"")
    )


@dataclass(frozen=True)
class Desktop:
    agent: Agent
    job: Job
    width: int
    height: int

    async def run(self, argv: Sequence[str], *, timeout_s: int = 15) -> Completed:
        """Run one foreground command with access to the desktop in this lease."""
        return await self.agent.run(
            argv,
            timeout_s=timeout_s,
            env={"DISPLAY": ":97", "XAUTHORITY": "/tmp/agentbox-display/authority"},
        )

    async def _checked(self, *argv):
        result = await self.run(argv)
        if result.code:
            raise AgentBoxError("ServiceUnavailable", "display operation failed")
        return result.stdout

    async def screenshot(self) -> bytes:
        """Return one lossless RGB PNG without persisting a host or guest file."""
        data = await self._checked("xwd", "-root", "-silent")
        return await asyncio.to_thread(_png, data, self.width, self.height)

    async def click(self, x: int, y: int, *, button: int = 1):
        if (
            type(x) is not int
            or type(y) is not int
            or not 0 <= x < self.width
            or not 0 <= y < self.height
            or type(button) is not int
            or button not in (1, 2, 3)
        ):
            raise ValueError("invalid pointer action")
        await self._checked("xdotool", "mousemove", str(x), str(y), "click", str(button))

    async def type_text(self, text: str):
        await self._checked("xdotool", "type", "--clearmodifiers", "--", text)

    async def key(self, keys: str):
        if not keys or keys.startswith("-"):
            raise ValueError("expected a key combination")
        await self._checked("xdotool", "key", "--clearmodifiers", keys)


@asynccontextmanager
async def desktop(
    group,
    name: str,
    *,
    image: str,
    application: Sequence[str] = (),
    width: int = 1024,
    height: int = 768,
    vcpus: int = 2,
    guest_memory=1024,
    lease_s: int = 180,
):
    if (
        type(width) is not int
        or type(height) is not int
        or not (320 <= width <= 1920 and 240 <= height <= 1080)
    ):
        raise ValueError("expected a desktop between 320x240 and 1920x1080")
    if isinstance(application, (str, bytes)):
        raise TypeError("expected an application argument list")
    await _check(group, "desktop", image, "none", vcpus, guest_memory)
    async with group.lease(
        name, image=image, vcpus=vcpus, guest_memory=guest_memory, lease_s=lease_s
    ) as agent:
        job = await agent.start(
            ["python3", "-IBS", "/agentbox/desktop.py", str(width), str(height), *application],
            service=True,
            timeout_s=lease_s,
        )
        await _started(job, b"agentbox-display-ready\n")
        yield Desktop(agent, job, width, height)
