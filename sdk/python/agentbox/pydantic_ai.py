"""Optional Pydantic AI WorkspaceBackend for offline, exclusive MicroVMs.

Importing the core SDK does not require Pydantic AI. A WorkspaceRef identifies
a Group, never a credential. The caller chooses when to release or destroy it.
"""

from __future__ import annotations

import asyncio
import json
import math
import os
import re
import warnings
from collections.abc import Mapping
from contextlib import suppress
from uuid import uuid4

from anyio import CancelScope
from pydantic_ai.workspaces import (
    CommandResult,
    FileEntry,
    WorkspaceCommand,
    WorkspaceError,
    WorkspaceOutputLimitError,
    WorkspaceRef,
    WorkspaceTimeoutError,
    WorkspaceUnavailableError,
)

from . import Agent, AgentBoxError, Client, Group, Workspace
from .group import select_profile
from .transport import require_capability
from .tree import MAX_FILE
from .workspace import PROJECT

_REF = re.compile(r"([a-f0-9]{32})\.([a-f0-9]{32})")
_LIMIT = 10 << 20
_PREVIEW = 64 << 10


def _identity(ref: WorkspaceRef) -> tuple[str, str]:
    if ref.provider != "agentbox" or not (match := _REF.fullmatch(ref.id)):
        raise ValueError("expected an AgentBox project reference")
    return match[1], "pydantic-" + match[2]


def _argv(command: WorkspaceCommand, shell: bool) -> list[str]:
    if isinstance(command, str):
        if not shell:
            raise TypeError("a command string requires shell=True")
        return ["/bin/sh", "-c", command]
    if shell or isinstance(command, bytes) or not all(type(arg) is str for arg in command):
        raise TypeError("pass an argv sequence of strings with shell=False")
    if not command or not command[0] or any("\0" in arg for arg in command):
        raise ValueError("invalid command")
    return list(command)


def _translate(error: AgentBoxError):
    if error.code in {"NotFound", "StaleLease", "PermissionDenied"}:
        raise WorkspaceUnavailableError("AgentBox workspace is unavailable") from error
    if error.code == "InvalidInput":
        raise WorkspaceError("unsupported command context or project file") from error
    # Preserve OutcomeUnknown so a caller can reconcile instead of replaying.
    raise error


class AgentBoxWorkspaceBackend:
    """One durable Group per ref. Only the current private VM holds a write lease."""

    def __init__(
        self,
        *,
        ref: WorkspaceRef | None = None,
        client: Client | None = None,
        image: str | None = None,
        vcpus: int = 1,
        guest_memory: str | int = 512,
        env: Mapping[str, str] | None = None,
        lease_s: int = 900,
        allow_dev: bool = False,
    ):
        if ref is not None:
            _identity(ref)
        if type(lease_s) is not int or not 1 <= lease_s <= 3600:
            raise ValueError("lease_s must be between 1 and 3600")
        self._ref = ref
        self._client = client
        self._image = image
        self._vcpus = vcpus
        self._guest_memory = guest_memory
        self._env = dict(env or {})
        self._lease_s = lease_s
        self._allow_dev = allow_dev
        self._project: Workspace | None = None
        self._pending = False
        self._lock = asyncio.Lock()

    @property
    def ref(self) -> WorkspaceRef | None:
        return self._ref

    @property
    def pending_changes(self) -> bool:
        """True if the running VM has edits that have not been checkpointed."""
        return self._pending

    def _connection(self):
        if self._client is None:
            self._client = Client.from_env()
        return self._client

    async def _open(self):
        if self._ref is None:
            raise WorkspaceUnavailableError("no workspace has been created")
        gid, name = _identity(self._ref)
        group = await Group.open(gid, client=self._connection())
        if group.name != name:
            raise WorkspaceUnavailableError("unrecognized workspace reference")
        return group

    async def _start(self):
        client = self._connection()
        info = await client.info()
        require_capability(info, "project_files")
        require_capability(info, "workspace")
        if not self._allow_dev and (
            info.get("dev") is not False
            or info.get("enforced") is not True
            or info.get("accel") != "kvm"
        ):
            raise WorkspaceUnavailableError("expected an enforced Linux KVM host")
        try:
            shape = select_profile(info, self._image, self._vcpus, self._guest_memory)
        except AgentBoxError as exc:
            raise WorkspaceUnavailableError("host did not approve the configured machine") from exc
        fresh = self._ref is None
        if fresh:
            nonce = uuid4().hex
            group = await Group.create(
                client=client,
                name="pydantic-" + nonce,
                cpu=self._vcpus,
                memory=shape["slot_memory_mib"],
                request_id=nonce,
            )
            self._ref = WorkspaceRef(provider="agentbox", id=f"{group.id}.{nonce}")
        else:
            group = await self._open()
        agent = None
        try:
            agent = await group.spawn(
                "worker",
                image=shape["image"],
                vcpus=self._vcpus,
                guest_memory=self._guest_memory,
                lease_s=self._lease_s,
            )
            self._project = await Workspace.checkout(agent)
            return self._project
        except BaseException:
            if fresh:
                await group.delete(force=True)
            elif agent is not None:
                await agent.stop()
            raise

    async def _ready(self) -> Workspace:
        try:
            if self._project:
                agent = self._project.agent
                if any(active.id == agent.id for active in await agent.group.agents()):
                    return self._project
                if self._pending:
                    raise WorkspaceUnavailableError(
                        "lease ended with uncommitted changes; reopen the last saved version by ref"
                    )
                self._project = None
            # Cancellation must not orphan a successful create or spawn.
            fresh = self._ref is None
            start = asyncio.create_task(self._start())
            try:
                return await asyncio.shield(start)
            except asyncio.CancelledError:
                with CancelScope(shield=True), suppress(Exception):
                    await start
                    if fresh:
                        await self.destroy()
                    else:
                        await self._release()
                raise
        except AgentBoxError as exc:
            _translate(exc)

    async def working_dir(self) -> str:
        async with self._lock:
            await self._ready()
            return PROJECT

    async def get_sandbox(self) -> Agent:
        async with self._lock:
            return (await self._ready()).agent

    async def _checkpoint(self, project: Workspace, *, defer_unreadable=False):
        self._pending = True
        try:
            await project.save()
        except AgentBoxError as exc:
            if exc.code != "FilePermissionDenied":
                _translate(exc)
            if not defer_unreadable:
                raise PermissionError("unreadable project entries prevent saving") from exc
            warnings.warn(
                "Project contains unreadable entries. Changes remain in the VM until "
                "the entries become readable or are removed. Release requires a saved project.",
                RuntimeWarning,
                stacklevel=3,
            )
        else:
            self._pending = False

    async def save(self):
        """Commit edits, including changes made directly through get_sandbox()."""
        async with self._lock:
            await self._checkpoint(await self._ready())

    async def _release(self):
        if self._project is None:
            return
        agent = self._project.agent
        try:
            try:
                await agent.stop()
            except AgentBoxError as exc:
                if exc.code != "CleanupPending":
                    raise
            await agent.group.wait_reclaimed(agent.batch_id)
        except AgentBoxError as exc:
            if exc.code != "NotFound":
                raise
        self._project = None

    async def release(self):
        """Return the lease and keep the last committed project for the next backend."""
        async with self._lock:
            if self._pending:
                await self._checkpoint(await self._ready())
            await self._release()

    async def destroy(self):
        """Delete only a matching, authorized project. May interrupt an active command."""
        if self._ref is None:
            return
        try:
            group = await self._open()
            await group.delete(force=True)
        except AgentBoxError as exc:
            if exc.code != "NotFound":
                _translate(exc)
        self._project = None
        self._pending = False

    async def run(
        self,
        command: WorkspaceCommand,
        *,
        shell=False,
        env=None,
        timeout=None,  # noqa: ASYNC109 - required by SupportsCommands
    ) -> CommandResult:
        return await self.run_in_directory(
            command, cwd=PROJECT, shell=shell, env=env, timeout=timeout
        )

    async def run_in_directory(
        self,
        command: WorkspaceCommand,
        *,
        cwd: str,
        shell=False,
        env=None,
        timeout=None,  # noqa: ASYNC109 - required by SupportsCommands
    ) -> CommandResult:
        argv = _argv(command, shell)
        if timeout is not None and (not math.isfinite(timeout) or timeout <= 0):
            raise ValueError("expected a positive finite command timeout")
        if cwd != PROJECT and not cwd.startswith(PROJECT + "/"):
            raise ValueError("cwd must be inside the checked-out project")
        values = {**self._env, **(env or {})}
        async with self._lock:
            project = await self._ready()
            try:
                result = await _execute(project.agent, argv, cwd, values, timeout)
                await self._checkpoint(project, defer_unreadable=True)
                return result
            except AgentBoxError as exc:
                _translate(exc)

    async def _file(self, op: str, path: str, data=b"") -> bytes:
        if len(data) > MAX_FILE:
            raise ValueError("file exceeds the AgentBox file limit")
        async with self._lock:
            project = await self._ready()
            try:
                result = await project.agent.run(
                    ["/usr/bin/python3", "-IBS", "/agentbox/files.py", op, path, str(len(data))],
                    stdin=data,
                )
                if result.code:
                    if result.code < 0 or result.code >= 126:
                        raise WorkspaceError("project file operation interrupted")
                    raise OSError(result.code, os.strerror(result.code), path)
                if op in {"write", "mkdir", "remove"}:
                    await self._checkpoint(project)
                return result.stdout
            except AgentBoxError as exc:
                _translate(exc)

    async def read_bytes(self, path: str) -> bytes:
        return await self._file("read", path)

    async def write_bytes(self, path: str, data: bytes):
        await self._file("write", path, data)

    async def stat(self, path: str) -> FileEntry:
        return FileEntry(**json.loads(await self._file("stat", path)))

    async def list_dir(self, path: str) -> list[FileEntry]:
        return [FileEntry(**item) for item in json.loads(await self._file("list", path))]

    async def make_dir(self, path: str):
        await self._file("mkdir", path)

    async def exists(self, path: str) -> bool:
        return json.loads(await self._file("exists", path))

    async def remove(self, path: str):
        if path in {PROJECT, "/workspace", "/"}:
            raise ValueError("cannot remove the workspace or its ancestors")
        await self._file("remove", path)


async def _execute(agent, argv, cwd, env, deadline_s):
    stdout, stderr = bytearray(), bytearray()
    total = 0

    def text(data):
        return data.decode("utf-8", errors="replace")

    async def collect(source, target):
        nonlocal total
        async for chunk in source:
            target.extend(chunk)
            total += len(chunk)
            if total > _LIMIT:
                raise WorkspaceOutputLimitError(
                    "AgentBox command output exceeded 10 MiB",
                    limit=_LIMIT,
                    stdout=text(stdout)[:_PREVIEW],
                    stderr=text(stderr)[:_PREVIEW],
                )

    start = asyncio.create_task(agent.exec(argv, cwd=cwd, env=env, timeout_s=3600))
    readers = []
    try:
        async with asyncio.timeout(deadline_s):
            stream = await asyncio.shield(start)
            await stream.close_stdin()
            readers = [
                asyncio.create_task(collect(source, target))
                for source, target in ((stream.stdout, stdout), (stream.stderr, stderr))
            ]
            await asyncio.gather(*readers)
            code = await stream.wait()
            return CommandResult(
                exit_code=code if code >= 0 else 128 - code,
                stdout=text(stdout),
                stderr=text(stderr),
            )
    except BaseException as exc:
        with CancelScope(shield=True):
            for reader in readers:
                reader.cancel()
            if readers:
                await asyncio.gather(*readers, return_exceptions=True)
            with suppress(AgentBoxError):
                stream = await start
                await stream.cancel()
        if isinstance(exc, TimeoutError):
            raise WorkspaceTimeoutError(
                "AgentBox command timed out", stdout=text(stdout), stderr=text(stderr)
            ) from exc
        raise
