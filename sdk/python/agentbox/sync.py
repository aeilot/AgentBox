"""Blocking clients for applications with no asyncio integration.

The owning client runs a private event loop. Enter the client before a lease
and exit it after the lease has been released. Closing a client never deletes
a Group or cancels work owned by another client.
"""

from __future__ import annotations

import asyncio
import os
import threading
from collections.abc import Coroutine, Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any, TypeVar

from .group import Agent as AsyncAgent
from .group import Artifact, ReclaimReport
from .group import Group as AsyncGroup
from .transport import Client as AsyncClient
from .transport import Completed

T = TypeVar("T")


class _Bridge:
    """Schedule on a single loop, including when called by another loop's worker."""

    def __init__(self):
        self._pid = os.getpid()
        self._changed = threading.Condition()
        self._active = 0
        self._closed = False
        ready = threading.Event()
        self._thread = threading.Thread(
            target=self._serve, args=(ready,), name="agentbox-client", daemon=True
        )
        self._thread.start()
        ready.wait()
        if not hasattr(self, "_loop"):
            raise RuntimeError("cannot start AgentBox client loop")

    def _serve(self, ready):
        try:
            with asyncio.Runner() as runner:
                self._loop = runner.get_loop()
                self._loop.call_soon(ready.set)
                self._loop.run_forever()
        finally:
            ready.set()

    def _check(self):
        if self._pid != os.getpid():
            raise RuntimeError("create a new client after fork")
        if threading.current_thread() is self._thread:
            raise RuntimeError("cannot call the blocking client from its own loop")

    def run(self, task: Coroutine[Any, Any, T]) -> T:
        try:
            self._check()
            with self._changed:
                if self._closed or not self._thread.is_alive():
                    raise RuntimeError("AgentBox client is closed")
                future = asyncio.run_coroutine_threadsafe(task, self._loop)
                self._active += 1
        except BaseException:
            task.close()
            raise
        try:
            return future.result()
        except BaseException:
            future.cancel()
            raise
        finally:
            with self._changed:
                self._active -= 1
                self._changed.notify_all()

    def close(self):
        self._check()
        with self._changed:
            if not self._closed:
                self._closed = True
                self._changed.wait_for(lambda: self._active == 0)
                if self._thread.is_alive():
                    self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join()


class Client:
    def __init__(self, socket: str | Path, token: str):
        self._client = AsyncClient(socket, token)
        self._io = _Bridge()

    @classmethod
    def from_env(cls) -> Client:
        return cls(
            os.environ["AGENTBOX_SOCKET"],
            Path(os.environ["AGENTBOX_TOKEN_FILE"]).read_text().strip(),
        )

    def __enter__(self) -> Client:
        return self

    def __exit__(self, *_):
        self.close()

    def close(self) -> None:
        self._io.close()

    def info(self) -> dict:
        return self._io.run(self._client.info())

    def groups(self) -> list[dict]:
        return self._io.run(self._client.groups())

    def create(
        self, *, name: str, cpu: int, memory: str | int, request_id: str | None = None
    ) -> Group:
        return Group(
            self,
            self._io.run(
                AsyncGroup.create(
                    client=self._client, name=name, cpu=cpu, memory=memory, request_id=request_id
                )
            ),
        )

    def open(self, group_id: str) -> Group:
        return Group(self, self._io.run(AsyncGroup.open(group_id, client=self._client)))


class Group:
    def __init__(self, client: Client, handle: AsyncGroup):
        self._io = client._io
        self._group = handle
        self.id, self.name = handle.id, handle.name

    @property
    def version(self) -> int:
        return self._group.version

    def stats(self) -> dict:
        return self._io.run(self._group.stats())

    def resize(self, **options) -> dict:
        return self._io.run(self._group.resize(**options))

    def spawn(self, name: str, **options) -> Agent:
        return Agent(self, self._io.run(self._group.spawn(name, **options)))

    def agents(self) -> list[Agent]:
        return [Agent(self, item) for item in self._io.run(self._group.agents())]

    @contextmanager
    def lease(self, name: str, **options) -> Iterator[Agent]:
        scope = self._group.lease(name, **options)
        handle = self._io.run(scope.__aenter__())
        try:
            yield Agent(self, handle)
        finally:
            self._io.run(scope.__aexit__(None, None, None))

    def wait_reclaimed(self, batch_id: str, timeout_s: int = 120) -> ReclaimReport:
        return self._io.run(self._group.wait_reclaimed(batch_id, timeout_s))

    def artifacts(self) -> list[Artifact]:
        return self._io.run(self._group.artifacts())

    def put(self, key: str, data: bytes, *, request_id=None) -> None:
        self._io.run(self._group.put(key, data, request_id=request_id))

    def get(self, key: str) -> bytes:
        return self._io.run(self._group.get(key))

    def remove(self, key: str, *, request_id=None) -> bool:
        return self._io.run(self._group.remove(key, request_id=request_id))

    def delete(self, *, force: bool = False, request_id=None) -> None:
        self._io.run(self._group.delete(force=force, request_id=request_id))


class Agent:
    def __init__(self, group: Group, handle: AsyncAgent):
        self.group = group
        self._agent = handle
        self.id, self.name = handle.id, handle.name
        self.batch_id, self.expires_ms = handle.batch_id, handle.expires_ms
        self.sharing = handle.sharing

    def run(self, argv: Sequence[str], **options) -> Completed:
        return self.group._io.run(self._agent.run(argv, **options))

    def run_application(self, args: Sequence[str] = (), **options) -> Completed:
        return self.group._io.run(self._agent.run_application(args, **options))

    def copy_in(self, source: str | Path, destination: str, *, request_id=None) -> None:
        self.group._io.run(self._agent.copy_in(source, destination, request_id=request_id))

    def copy_out(self, source: str, destination: str | Path, *, request_id=None) -> None:
        self.group._io.run(self._agent.copy_out(source, destination, request_id=request_id))

    def stop(self, *, request_id=None) -> None:
        self.group._io.run(self._agent.stop(request_id=request_id))
