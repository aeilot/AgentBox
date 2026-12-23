"""Opt-in migration of selected Python Box, SimpleBox and CodeBox operations.

Every runtime is explicitly bound to a Group. This module never installs a
boxlite import alias, locates an image registry or starts a host service.
"""

from __future__ import annotations

import asyncio
import math
import os
import re
import stat
from collections.abc import Mapping
from contextlib import asynccontextmanager, contextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from uuid import uuid4

from . import sync as blocking
from ._native import Box, BoxInfo, BoxOptions
from ._native import CopyOptions as CopyOptions
from .group import Agent, Group, select_profile
from .transport import AgentBoxError
from .wheels import Wheelhouse

_ASYNC = ContextVar("agentbox_compat", default=None)
_SYNC = ContextVar("agentbox_compat_sync", default=None)
_DIGEST = re.compile("sha256:[0-9a-f]{64}")


@dataclass(frozen=True)
class ExecResult:
    exit_code: int
    stdout: str
    stderr: str
    error_message: str | None = None
    stdout_truncated: bool = False
    stderr_truncated: bool = False


@dataclass
class _Held:
    agent: Agent
    spec: tuple
    reuse: bool
    refs: int = 1
    serial: asyncio.Lock = field(default_factory=asyncio.Lock)
    cleanup: str = field(default_factory=lambda: uuid4().hex)

    async def reclaim(self):
        try:
            await self.agent.stop(request_id=self.cleanup)
        except AgentBoxError as exc:
            if exc.code not in ("StaleLease", "CleanupPending"):
                raise
        await self.agent.group.wait_reclaimed(self.agent.batch_id)


class Boxlite:
    """A migration scope. Only overlapping, explicit name reuse shares one Agent."""

    def __init__(
        self,
        group: Group,
        *,
        images: Mapping[str, str] | None = None,
        default_image: str | None = None,
        lease_s: int = 900,
        wheelhouse: Wheelhouse | None = None,
        allow_dev: bool = False,
    ):
        if not isinstance(group, Group):
            raise TypeError("an asyncio Group is required")
        if type(lease_s) is not int or not 1 <= lease_s <= 3600 or type(allow_dev) is not bool:
            raise ValueError("invalid lease or development option")
        self._images = dict(images or {})
        if any(
            not key or key.startswith("sha256:") or not _DIGEST.fullmatch(value)
            for key, value in self._images.items()
        ):
            raise ValueError("image aliases must point to exact approved guest digests")
        self._group = group
        self._allow_dev = allow_dev
        self._lease_s = lease_s
        self._default_image = default_image
        self._wheelhouse = wheelhouse
        self._guard = asyncio.Lock()
        self._held: dict[str, _Held] = {}
        self._closed = False
        self._token = None

    @classmethod
    def default(cls):
        runtime = _ASYNC.get()
        if not isinstance(runtime, cls) or runtime._closed:
            raise RuntimeError("bind a compatibility runtime to a Group first")
        return runtime

    async def create(self, options: BoxOptions, name: str | None = None) -> Box:
        if not isinstance(options, BoxOptions):
            raise TypeError("expected BoxOptions")
        box = SimpleBox(
            options.image,
            runtime=self,
            name=name,
            cpus=options.cpus,
            memory_mib=options.memory_mib,
            working_dir=options.working_dir,
            env=options.env,
            auto_remove=options.auto_remove,
        )
        return Box(await box.start())

    async def list_info(self) -> list[BoxInfo]:
        """Report this runtime's live handles, even if other clients use the Group."""
        async with self._guard:
            if self._closed:
                raise RuntimeError("closed runtime")
            live = {agent.id for agent in await self._group.agents()}
            return [
                BoxInfo(held.agent.id, name, *held.spec[:3])
                for name, held in sorted(self._held.items())
                if held.refs > 0 and held.agent.id in live
            ]

    async def __aenter__(self):
        if self._closed or self._token is not None:
            raise RuntimeError("runtime already entered or closed")
        self._token = _ASYNC.set(self)
        return self

    async def __aexit__(self, *_):
        _ASYNC.reset(self._token)
        self._token = None
        await self.close()

    async def close(self):
        async with self._guard:
            self._closed = True
            errors = []
            for name, held in list(self._held.items()):
                async with held.serial:
                    try:
                        await held.reclaim()
                    except AgentBoxError as exc:
                        errors.append(exc)
                    else:
                        del self._held[name]
            if errors:
                raise errors[0]

    async def _start(self, box):
        async with self._guard:
            if self._closed or box._held is not None or box.created is not None:
                raise RuntimeError("closed runtime or previously started box")
            info = await self._group._client.info()
            if not self._allow_dev and (
                info.get("dev") is not False
                or info.get("enforced") is not True
                or info.get("accel") != "kvm"
            ):
                raise AgentBoxError(
                    "IsolationUnavailable", "an enforced Linux KVM host is required"
                )
            ref = box.image if box.image is not None else self._default_image
            digest = info["image"] if ref is None else self._images.get(ref, ref)
            if not _DIGEST.fullmatch(digest):
                raise AgentBoxError("IsolationUnavailable", "image has no approved mapping")
            shape = select_profile(info, digest, box.cpus, box.memory_mib)
            if shape.get("tools") or shape.get("network") != "none":
                raise AgentBoxError("IsolationUnavailable", "expected a private offline guest")
            spec = (digest, box.cpus, box.memory_mib, box._cwd, tuple(sorted(box._env.items())))
            held = self._held.get(box.name)
            if held is not None:
                if not (held.reuse and box._reuse and spec == held.spec and held.refs > 0):
                    raise AgentBoxError("Conflict", "incompatible or duplicate box name")
                # A lease may have expired between two opens. Revalidate the
                # original handle and never silently substitute another VM.
                await self._group.agent(held.agent.id)
                held.refs += 1
                box.created = False
            else:
                agent = await self._group.spawn(
                    box.name,
                    image=digest,
                    vcpus=box.cpus,
                    guest_memory=box.memory_mib,
                    lease_s=self._lease_s,
                )
                held = _Held(agent, spec, box._reuse)
                self._held[box.name] = held
                box.created = True
            box._held = held

    async def _stop(self, box):
        async with self._guard:
            held = box._held
            if held is None or self._held.get(box.name) is not held:
                box._held = None
                return
            async with held.serial:
                if held.refs:
                    held.refs -= 1
                if held.refs == 0:
                    # Fence further operations before sending stop. Keep the
                    # cleanup ID reachable until we receive the receipt.
                    await held.reclaim()
                    del self._held[box.name]
                box._held = None


def _environment(env):
    items = env.items() if isinstance(env, Mapping) else env
    result = {}
    for key, value in items if items is not None else ():
        if not isinstance(key, str) or not isinstance(value, str) or key in result:
            raise ValueError("expected unique string environment entries")
        result[key] = value
    return result


class SimpleBox:
    """Exclusive offline Agent with a BoxLite-style command interface."""

    def __init__(
        self,
        image=None,
        *,
        runtime=None,
        name=None,
        cpus=None,
        memory_mib=None,
        working_dir="/workspace",
        env=None,
        reuse_existing=False,
        auto_remove=True,
    ):
        self._runtime = runtime if runtime is not None else _ASYNC.get()
        if not isinstance(self._runtime, Boxlite):
            raise RuntimeError("bind a compatibility runtime to a Group first")
        if (
            auto_remove is not True
            or type(reuse_existing) is not bool
            or (reuse_existing and not name)
        ):
            raise ValueError("explicit name required for reuse, auto_remove must be true")
        self.image = image
        self.name = name if name is not None else "box-" + uuid4().hex
        if not isinstance(self.name, str) or not self.name:
            raise ValueError("expected a nonempty name")
        self.cpus = 1 if cpus is None else cpus
        self.memory_mib = 512 if memory_mib is None else memory_mib
        if (
            type(self.cpus) not in (int, float)
            or not (1 <= self.cpus <= 16)
            or int(self.cpus) != self.cpus
        ):
            raise ValueError("expected whole vCPUs")
        self.cpus = int(self.cpus)
        if type(self.memory_mib) is not int or self.memory_mib < 1:
            raise ValueError("expected positive MiB")
        if (
            not isinstance(working_dir, str)
            or working_dir.split("/")[:2] != ["", "workspace"]
            or any(item in ("", ".", "..") for item in working_dir.split("/")[2:])
        ):
            raise ValueError("working_dir must be /workspace or a child directory")
        self._cwd = working_dir
        self._env = _environment(env)
        self._reuse = reuse_existing
        self._held: _Held | None = None
        self.created: bool | None = None

    def _current(self):
        if not self._held or not self._held.refs or self._runtime._closed:
            raise RuntimeError("box has not been started or is closed")
        return self._held

    @property
    def id(self):
        return self._current().agent.id

    async def start(self):
        await self._runtime._start(self)
        return self

    async def __aenter__(self):
        return await self.start()

    async def __aexit__(self, *_):
        await self.stop()

    async def stop(self):
        await self._runtime._stop(self)

    shutdown = stop

    @asynccontextmanager
    async def _exclusive(self):
        async with self._current().serial:
            yield self._current().agent

    async def _launch(self, agent, command, args, env, user, seconds, cwd):
        if user is not None and user not in ("agent", "65534", "65534:65534"):
            raise AgentBoxError("IsolationUnavailable", "only the guest tenant user is available")
        return await agent.exec(
            [command, *args],
            cwd=self._cwd if cwd is None else cwd,
            env={**self._env, **_environment(env)},
            timeout_s=seconds,
        )

    async def exec(
        self,
        cmd: str,
        *args: str,
        env=None,
        user=None,
        timeout=None,  # noqa: ASYNC109 - SimpleBox uses timeout
        cwd=None,
        sync=False,
        max_output_bytes=None,
    ) -> ExecResult:
        if type(sync) is not bool or (max_output_bytes is not None and not sync):
            raise ValueError("max_output_bytes requires sync=True")
        limit = (1 << 20) if max_output_bytes is None else max_output_bytes
        if type(limit) is not int or not 1024 <= limit <= 10 << 20:
            raise ValueError("invalid per-stream capture limit")
        seconds = (30 if sync else 3600) if timeout is None else timeout
        if type(seconds) not in (int, float) or not 0 < seconds <= (300 if sync else 3600):
            raise ValueError("timeout outside supported range")
        async with self._exclusive() as agent:
            execution = await self._launch(agent, cmd, args, env, user, math.ceil(seconds), cwd)
            try:
                async with asyncio.timeout(seconds):
                    await execution.close_stdin()
                    output = await execution.collect()
            except TimeoutError:
                await execution.cancel()
                output = await execution.collect()
            except asyncio.CancelledError:
                with suppress(AgentBoxError, TimeoutError):
                    await asyncio.wait_for(execution.cancel(), 5)
                execution.disconnect()
                raise
        stdout, stderr = output.stdout, output.stderr
        end = limit if sync else None
        return ExecResult(
            output.code,
            stdout[:end].decode(errors="replace"),
            stderr[:end].decode(errors="replace"),
            stdout_truncated=sync and len(stdout) > limit,
            stderr_truncated=sync and len(stderr) > limit,
        )

    async def copy_in(self, host_path, container_dest, *, overwrite=False, follow_symlinks=False):
        if overwrite or follow_symlinks:
            raise ValueError("only exclusive copies without links are supported")
        if container_dest.endswith("/"):
            # The caller requires an existing directory. Never silently turn
            # a missing one into a renamed file.
            container_dest += Path(host_path).name
        async with self._exclusive() as agent:
            await agent.copy_in(host_path, container_dest)

    async def copy_out(self, container_src, host_dest, *, overwrite=False, follow_symlinks=False):
        if overwrite or follow_symlinks:
            raise ValueError("only exclusive copies without links are supported")
        async with self._exclusive() as agent:
            await agent.copy_out(container_src, host_dest)


def _script(path):
    with os.fdopen(
        os.open(path, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK), "rb"
    ) as source:
        info = os.fstat(source.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > 65536:
            raise ValueError("expected a small regular script file")
        data = source.read(info.st_size + 1)
        if len(data) != info.st_size:
            raise ValueError("script changed")
        return data.decode("utf-8")


class CodeBox(SimpleBox):
    """Use the pinned Python interpreter and an optional offline wheelhouse."""

    async def run(self, code: str, timeout: float | None = None) -> str:  # noqa: ASYNC109 - existing call signature
        return (await self.exec("/usr/bin/python3", "-c", code, timeout=timeout)).stdout

    async def run_script(self, script_path):
        return await self.run(await asyncio.to_thread(_script, script_path))

    async def install_package(self, package):
        return await self.install_packages(package)

    async def install_packages(self, *packages):
        source = self._runtime._wheelhouse
        if source is None:
            raise AgentBoxError("Unsupported", "configure a pinned offline wheelhouse")
        async with self._exclusive() as agent:
            return await source.install(agent, *packages)


class SyncBoxlite:
    """Use the existing blocking client's loop and Group."""

    def __init__(self, group: blocking.Group, **options):
        if not isinstance(group, blocking.Group):
            raise TypeError("a blocking Group is required")
        self._io = group._io
        self._async = Boxlite(group._group, **options)
        self._token = None

    @classmethod
    @contextmanager
    def default(cls):
        runtime = _SYNC.get()
        if runtime is None:
            raise RuntimeError("bind a compatibility runtime to a Group first")
        yield runtime

    def __enter__(self):
        if self._token is not None or self._async._closed:
            raise RuntimeError("runtime already entered or closed")
        self._token = _SYNC.set(self)
        return self

    def __exit__(self, *_):
        _SYNC.reset(self._token)
        self._token = None
        self.close()

    def close(self):
        self._io.run(self._async.close())


class SyncSimpleBox:
    _kind = SimpleBox

    def __init__(self, image=None, *, runtime=None, reuse_existing=False, **options):
        selected = runtime if runtime is not None else _SYNC.get()
        if not isinstance(selected, SyncBoxlite):
            raise RuntimeError("bind a blocking runtime to a Group first")
        self._io = selected._io
        self._box = self._kind(
            image, runtime=selected._async, reuse_existing=reuse_existing, **options
        )

    @property
    def id(self):
        return self._box.id

    @property
    def created(self):
        return self._box.created

    def start(self):
        self._io.run(self._box.start())
        return self

    def __enter__(self):
        return self.start()

    def __exit__(self, *_):
        self.stop()

    def stop(self):
        self._io.run(self._box.stop())

    shutdown = stop

    def exec(self, cmd, *args, **options):
        return self._io.run(self._box.exec(cmd, *args, **options))

    def copy_in(self, host_path, container_dest, **options):
        self._io.run(self._box.copy_in(host_path, container_dest, **options))

    def copy_out(self, container_src, host_dest, **options):
        self._io.run(self._box.copy_out(container_src, host_dest, **options))


class SyncCodeBox(SyncSimpleBox):
    _kind = CodeBox

    def run(self, code, timeout=None):
        return self._io.run(self._box.run(code, timeout))

    def run_script(self, script_path):
        return self._io.run(self._box.run_script(script_path))

    def install_package(self, package):
        return self._io.run(self._box.install_package(package))

    def install_packages(self, *packages):
        return self._io.run(self._box.install_packages(*packages))
