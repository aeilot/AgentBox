"""An explicit single-writer checkout. Files are separate from the global VM baseline."""

from __future__ import annotations

import asyncio
import base64
import hashlib
from contextlib import suppress
from typing import TYPE_CHECKING

from . import tree
from .transport import AgentBoxError, Completed, request_key

if TYPE_CHECKING:
    from .group import Agent, Group

CHUNK = 128 << 10
PROJECT = "/workspace/project"


async def download(group: Group, metadata: dict, *, volume: str | None = None) -> bytes:
    size = metadata["bytes"]
    if size == 0:
        raise AgentBoxError("NotFound", "workspace has no saved version")
    if not 0 < size <= tree.MAX_BYTES:
        raise AgentBoxError("InvalidData", "invalid workspace size")
    data = bytearray()
    while len(data) < size:
        if volume is None:
            part = await group._workspace("read", version=metadata["version"], offset=len(data))
        else:
            part = await group._volume(
                "read", volume=volume, version=metadata["version"], offset=len(data)
            )
        block = base64.b64decode(part["data"], validate=True)
        if len(block) != min(CHUNK, size - len(data)):
            raise AgentBoxError("InvalidData", "invalid workspace chunk")
        data.extend(block)
    if hashlib.sha256(data).hexdigest() != metadata["sha256"]:
        raise AgentBoxError("InvalidData", "workspace digest mismatch")
    return bytes(data)


class Workspace:
    """One checked-out directory owned by a Group and leased to one Agent."""

    path = PROJECT

    def __init__(self, agent: Agent, lease: dict, auto_save: bool):
        self.agent = agent
        self._writer = lease["writer"]
        self._metadata = lease["workspace"]
        self._closed = False
        self._lock = asyncio.Lock()
        self.auto_save = auto_save

    @property
    def version(self) -> int:
        return self._metadata["version"]

    @classmethod
    async def checkout(cls, agent: Agent, *, auto_save=False, source=None, expected_version=None):
        group = agent.group
        lease = await group._workspace("acquire", agent=agent.id)
        project = cls(agent, lease, auto_save)
        try:
            if expected_version is not None and expected_version != project.version:
                raise AgentBoxError("Conflict", "workspace version changed")
            if source is not None:
                if expected_version is None:
                    raise ValueError("import requires an expected version")
                data = await asyncio.to_thread(tree.pack, source)
                if tree.entries(data)[0][1] != tree.DIRECTORY:
                    raise ValueError("expected a directory")
                await agent._tree("checkout", project.path, data)
            elif project._metadata["bytes"]:
                data = await download(group, project._metadata)
                await agent._tree("checkout", project.path, data)
            else:
                made = await agent.run(["mkdir", project.path])
                if made.code:
                    raise AgentBoxError("Conflict", "checkout directory is unavailable")
            return project
        except BaseException:
            with suppress(AgentBoxError):
                await project.release()
            raise

    def _active(self):
        if self._closed:
            raise AgentBoxError("StaleLease", "workspace writer has been released")

    async def run(self, argv, *, cwd=None, **options) -> Completed:
        """Run in this checkout. Automatic saving includes ordinary nonzero exits."""
        async with self._lock:
            self._active()
            if cwd is not None and cwd != self.path and not cwd.startswith(self.path + "/"):
                raise ValueError("expected a directory within the project")
            result = await self.agent.run(argv, cwd=cwd or self.path, **options)
            if self.auto_save:
                await self._save(None)
            return result

    async def save(self, *, request_id: str | None = None) -> dict:
        """Publish all regular files under the project after validating the base version."""
        async with self._lock:
            self._active()
            return await self._save(request_id)

    async def _save(self, request_id):
        data = await self.agent._tree("pack", self.path)
        digest = hashlib.sha256(data).hexdigest()
        if digest == self._metadata["sha256"]:
            # Never report success on a stale or expired writer, even for a no-op.
            return await self._refresh()
        operation = self.agent.group._workspace
        base = request_key(request_id)
        prefix = "save/" + hashlib.sha256(base.encode()).hexdigest()
        receipt = await operation(
            "begin",
            writer=self._writer,
            version=self.version,
            bytes=len(data),
            sha256=digest,
            request_id=prefix + "/start",
        )
        upload = receipt["upload"]
        try:
            for offset in range(0, len(data), CHUNK):
                await operation(
                    "append",
                    writer=self._writer,
                    upload=upload,
                    offset=offset,
                    data=base64.b64encode(data[offset : offset + CHUNK]).decode("ascii"),
                    request_id=f"{prefix}/{offset}",
                )
            self._metadata = await operation(
                "commit", writer=self._writer, upload=upload, request_id=base
            )
        except BaseException:
            # Abort can remove only this staged upload. Never roll back a published version.
            with suppress(AgentBoxError):
                await operation("abort", writer=self._writer, upload=upload)
            raise
        return dict(self._metadata)

    async def _refresh(self):
        result = await self.agent.group._workspace("check", writer=self._writer)
        if result["version"] != self.version:
            raise AgentBoxError("Conflict", "workspace version changed")
        return result

    async def release(self):
        """Release the writer. Unpublished edits remain only on the current VM."""
        async with self._lock:
            if not self._closed:
                await self.agent.group._workspace("release", writer=self._writer)
                self._closed = True
