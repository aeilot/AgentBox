"""Portable Group projects. A file is exactly one checked ABXT directory tree."""

import asyncio
import hashlib
import os
import stat
from dataclasses import dataclass, field
from pathlib import Path
from uuid import uuid4

from . import tree
from .transport import AgentBoxError, close, request_key, require_capability, response


@dataclass(frozen=True)
class WorkspaceArchive:
    data: bytes = field(repr=False)
    sha256: str = field(init=False)
    count: int = field(init=False)

    def __post_init__(self):
        if not isinstance(self.data, bytes):
            raise TypeError("expected immutable bytes")
        entries = tree.entries(self.data)
        if entries[0][1] != tree.DIRECTORY:
            raise ValueError("expected a directory tree")
        object.__setattr__(self, "sha256", hashlib.sha256(self.data).hexdigest())
        object.__setattr__(self, "count", len(entries))

    @classmethod
    def pack(cls, directory: str | Path):
        """Use a neutral root name so local filenames never enter the metadata."""
        return cls(tree.pack(directory, root="project"))

    @classmethod
    def read(cls, source: str | Path, *, sha256: str):
        """Verify the digest obtained from the source before extracting or importing."""
        fd = os.open(source, os.O_RDONLY | os.O_CLOEXEC | os.O_NONBLOCK | os.O_NOFOLLOW)
        with os.fdopen(fd, "rb") as file:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= tree.MAX_BYTES:
                raise ValueError("expected a bounded regular archive")
            data = file.read(tree.MAX_BYTES + 1)
        if len(data) != info.st_size or hashlib.sha256(data).hexdigest() != sha256:
            raise ValueError("archive digest mismatch")
        return cls(data)

    def summary(self) -> dict:
        return dict(format="ABXT/1", bytes=len(self.data), entries=self.count, sha256=self.sha256)

    def extract(self, destination: str | Path):
        """Rehearse in a fresh directory. No files are executed or replaced."""
        tree.publish(self.data, destination, exact=True)

    def write(self, destination: str | Path):
        """Publish a complete private file exclusively and durably on the local filesystem."""
        with tree.location(destination, False) as (parent, name):
            stage = ".agentbox-" + uuid4().hex
            flags = os.O_CREAT | os.O_WRONLY | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
            fd = os.open(stage, flags, 0o600, dir_fd=parent)
            try:
                with os.fdopen(fd, "wb") as target:
                    target.write(self.data)
                    target.flush()
                    os.fsync(target.fileno())
                os.link(stage, name, src_dir_fd=parent, dst_dir_fd=parent, follow_symlinks=False)
            finally:
                os.unlink(stage, dir_fd=parent)
            os.fsync(parent)


async def upload(group, archive, version, key, *, command=None):
    if not isinstance(archive, WorkspaceArchive):
        raise TypeError("expected a WorkspaceArchive")
    if type(version) is not int or version < 0:
        raise ValueError("expected a non-negative destination version")
    client = group._client
    require_capability(await client.info(), "workspace_archive" if command is None else "volumes")
    command = command or dict(
        op="import_workspace",
        group=group.id,
        version=version,
        bytes=len(archive.data),
        sha256=archive.sha256,
    )
    reply, reader, writer = await client._begin(command, request_key(key))
    try:
        # A durable replay immediately returns the original receipt.
        if reply == {"ready": len(archive.data)}:
            async with asyncio.timeout(35):
                for offset in range(0, len(archive.data), 128 << 10):
                    writer.write(archive.data[offset : offset + (128 << 10)])
                    await writer.drain()
                writer.write_eof()
                reply = await response(reader)
        if (reply.get("sha256"), reply.get("bytes"), reply.get("version")) != (
            archive.sha256,
            len(archive.data),
            version + 1,
        ):
            raise AgentBoxError("OutcomeUnknown", "invalid import receipt")
        return reply
    except (OSError, TimeoutError) as exc:
        raise AgentBoxError("OutcomeUnknown", "archive transfer interrupted") from exc
    finally:
        await close(writer)
