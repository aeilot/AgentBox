"""Low-level migration handles scoped to an explicitly bound compatibility runtime."""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING

from .transport import AgentBoxError, Execution

if TYPE_CHECKING:
    from .compat import SimpleBox

Environment = Mapping[str, str] | Sequence[tuple[str, str]]


@dataclass(frozen=True)
class BoxOptions:
    image: str | None = None
    cpus: int | None = None
    memory_mib: int | None = None
    working_dir: str = "/workspace"
    env: Environment | None = None
    auto_remove: bool = True


@dataclass(frozen=True)
class CopyOptions:
    """Existing destinations may be directories. Never replace files or follow links."""

    recursive: bool = True
    overwrite: bool = False
    follow_symlinks: bool = False

    def __post_init__(self):
        if (
            self.recursive is not True
            or self.overwrite is not False
            or self.follow_symlinks is not False
        ):
            raise ValueError("requires recursive=True, overwrite=False and follow_symlinks=False")


@dataclass(frozen=True)
class BoxState:
    status: str = "running"
    pid: None = None


@dataclass(frozen=True)
class BoxInfo:
    id: str
    name: str
    image: str
    cpus: int
    memory_mib: int
    state: BoxState = BoxState()


@dataclass(frozen=True)
class ExitStatus:
    exit_code: int
    error_message: str | None = None


class Stdin:
    def __init__(self, stream: Execution):
        self._stream = stream
        self._closed = False

    async def send_input(self, data: bytes):
        if not isinstance(data, (bytes, bytearray, memoryview)):
            raise TypeError("expected binary input")
        await self._stream.write(bytes(data))

    async def close(self):
        await self._stream.close_stdin()
        self._closed = True

    async def is_closed(self):
        return self._closed


class Command:
    """The caller may take each stream once. Waiting never issues another command."""

    def __init__(self, stream: Execution):
        self._stream = stream
        self._available = dict(stdin=Stdin(stream), stdout=stream.stdout, stderr=stream.stderr)

    def id(self):
        return self._stream.id

    def _take(self, name):
        if name not in self._available:
            raise RuntimeError(f"{name} stream not available")
        return self._available.pop(name)

    def stdin(self):
        return self._take("stdin")

    def stdout(self):
        return self._take("stdout")

    def stderr(self):
        return self._take("stderr")

    async def wait(self) -> ExitStatus:
        return ExitStatus(await self._stream.wait())

    async def kill(self):
        await self._stream.cancel()


def _args(args):
    if args is None:
        return []
    if (
        isinstance(args, (str, bytes))
        or not isinstance(args, Sequence)
        or not all(isinstance(item, str) for item in args)
    ):
        raise TypeError("expected a sequence of arguments")
    return list(args)


class Box:
    """A private, already allocated lease. Closing it does not delete the Group."""

    def __init__(self, box: SimpleBox):
        self._box = box
        self.id = box.id
        self.name = box.name

    async def start(self):
        # Boxlite.create already performed admission. Check that the same lease survives.
        held = self._box._current()
        await held.agent.group.agent(self.id)

    async def stop(self):
        await self._box.stop()

    async def exec(
        self, command, args=None, env=None, tty=False, user=None, timeout_secs=None, cwd=None
    ):
        if tty is not False:
            raise AgentBoxError("Unsupported", "use Agent.start(terminal=...) for a PTY")
        seconds = 3600 if timeout_secs is None else timeout_secs
        if (
            type(seconds) not in (int, float)
            or not 1 <= seconds <= 3600
            or math.floor(seconds) != seconds
        ):
            raise ValueError("use a whole-second timeout between 1 and 3600")
        async with self._box._exclusive() as agent:
            stream = await self._box._launch(
                agent, command, _args(args), env, user, int(seconds), cwd
            )
        return Command(stream)

    async def exec_sync(
        self,
        command,
        args=None,
        env=None,
        user=None,
        timeout_secs=None,
        cwd=None,
        max_output_bytes=None,
    ):
        return await self._box.exec(
            command,
            *_args(args),
            env=env,
            user=user,
            timeout=timeout_secs,
            cwd=cwd,
            sync=True,
            max_output_bytes=max_output_bytes,
        )

    async def copy_in(self, host_path, container_dest, copy_options=None):
        if copy_options is not None and not isinstance(copy_options, CopyOptions):
            raise TypeError("expected CopyOptions")
        await self._box.copy_in(host_path, container_dest)

    async def copy_out(self, container_src, host_dest, copy_options=None):
        if copy_options is not None and not isinstance(copy_options, CopyOptions):
            raise TypeError("expected CopyOptions")
        await self._box.copy_out(container_src, host_dest)
