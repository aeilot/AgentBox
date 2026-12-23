"""Group-scoped volumes. A checkout is a private copy with an explicit save."""

from __future__ import annotations

import asyncio
import hashlib
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from . import tree
from .archive import WorkspaceArchive, upload
from .transport import AgentBoxError, Completed
from .workspace import download

if TYPE_CHECKING:
    from .group import Agent, Group


def empty_directory() -> bytes:
    root = b"project"
    body = tree.MAGIC + tree.HEADER.pack(len(root), tree.DIRECTORY, 0) + root
    return body + hashlib.sha256(body).digest()


async def publish(
    group: Group, volume: str, version: int, archive: WorkspaceArchive, request_id, agent=None
) -> dict:
    if not isinstance(archive, WorkspaceArchive):
        raise TypeError("expected a WorkspaceArchive")
    command = dict(
        op="volume",
        group=group.id,
        action=dict(
            kind="publish",
            volume=volume,
            version=version,
            bytes=len(archive.data),
            sha256=archive.sha256,
            agent=agent,
        ),
    )
    result = await upload(group, archive, version, request_id, command=command)
    if result.get("id") != volume or result.get("sealed") is not False:
        raise AgentBoxError("OutcomeUnknown", "invalid volume receipt")
    return result


@dataclass(frozen=True)
class Volume:
    """An immutable reference to one observed head. Only sealed heads retain old content."""

    group: Group = field(repr=False)
    id: str
    name: str
    version: int
    sealed: bool
    bytes: int
    sha256: str | None

    async def refresh(self) -> Volume:
        return await self.group.open_volume(self.id)

    async def fork(
        self, name: str, *, sealed: bool = False, request_id: str | None = None
    ) -> Volume:
        """Share blocks within this Group. A sealed fork can only be read, forked or deleted."""
        head = await self.group._volume(
            "fork",
            volume=self.id,
            version=self.version,
            name=name,
            sealed=sealed,
            request_id=request_id,
        )
        return Volume(self.group, **head)

    async def delete(self, *, request_id: str | None = None) -> None:
        await self.group._volume(
            "delete", volume=self.id, version=self.version, request_id=request_id
        )

    async def download(self) -> WorkspaceArchive:
        """Read one pinned version or fail if a writer published during the transfer."""
        metadata = dict(version=self.version, bytes=self.bytes, sha256=self.sha256)
        return WorkspaceArchive(await download(self.group, metadata, volume=self.id))

    async def publish(self, archive: WorkspaceArchive, *, request_id: str | None = None) -> Volume:
        """Return a new head after a conditional, atomic replacement."""
        result = await publish(self.group, self.id, self.version, archive, request_id)
        return Volume(self.group, **result)

    async def checkout(self, agent: Agent, path: str) -> VolumeCheckout:
        """Use a new path under /workspace in an exclusive Agent from the same client and Group."""
        if agent.group.id != self.group.id or agent.group._client is not self.group._client:
            raise ValueError("expected an Agent from this Group and client")
        if agent.sharing != "exclusive":
            raise AgentBoxError("IsolationUnavailable", "volume checkout requires exclusive use")
        if not isinstance(path, str) or not path.startswith("/workspace/"):
            raise ValueError("expected an absolute path below /workspace")
        tree.components(path[len("/workspace/") :])
        if self.bytes:
            data = (await self.download()).data
        else:
            if self != await self.refresh():
                raise AgentBoxError("Conflict", "volume version changed")
            data = empty_directory()
        await agent._tree("checkout", path, data)
        return VolumeCheckout(self, agent, path)


class VolumeCheckout:
    """Copies do not lock the volume. Save checks the lease and the observed head."""

    def __init__(self, volume: Volume, agent: Agent, path: str):
        self.volume = volume
        self.agent = agent
        self.path = path
        self._lock = asyncio.Lock()

    async def run(self, argv, **options) -> Completed:
        async with self._lock:
            return await self.agent.run(argv, cwd=self.path, **options)

    async def save(self, *, request_id: str | None = None) -> Volume:
        async with self._lock:
            current = self.volume
            if current.sealed:
                raise AgentBoxError("Conflict", "volume is sealed")
            archive = WorkspaceArchive(await self.agent._tree("pack", self.path))
            result = await publish(
                current.group, current.id, current.version, archive, request_id, self.agent.id
            )
            self.volume = Volume(current.group, **result)
            return self.volume
