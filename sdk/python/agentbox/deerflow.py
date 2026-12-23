"""Optional provider for DeerFlow's synchronous sandbox and execution lease APIs.

DeerFlow supplies the actual command, file, search and download adapter.
AgentBox supplies exclusive offline VMs and generation-scoped parking.
Install this provider explicitly in a gateway that authenticates the user.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import threading
import time
from collections.abc import Mapping
from contextlib import suppress
from dataclasses import dataclass
from uuid import uuid4

from deerflow.community.boxlite.box import BoxliteBox
from deerflow.sandbox.exceptions import SandboxCapacityExceededError, SandboxRuntimeError
from deerflow.sandbox.sandbox_provider import SandboxProvider

from .group import Group, ParkedSession, Session, select_profile
from .sync import _Bridge
from .transport import AgentBoxError, require_capability

_Scope = tuple[str, str]
_DIRS = ["/workspace/user-data/" + name for name in ("workspace", "uploads", "outputs")]
_DIRS.append("/workspace/skills")


@dataclass(frozen=True)
class _Result:
    exit_code: int
    stdout: str
    stderr: str


class _Guest:
    """The small part of the async exec interface used by DeerFlow."""

    def __init__(self, session: Session):
        self.session = session
        self.lock = asyncio.Lock()
        self.closed = False

    async def exec(self, *argv: str, env=None, timeout=None):  # noqa: ASYNC109 - DeerFlow API
        seconds = 60 if timeout is None else timeout
        if type(seconds) not in (int, float) or not 0 < seconds <= 3600:
            raise ValueError("timeout must be positive and at most 3600 seconds")
        async with asyncio.timeout(seconds), self.lock:
            if self.closed:
                raise RuntimeError("sandbox has been closed")
            try:
                execution = await self.session.agent.exec(
                    argv, env=env, timeout_s=math.ceil(seconds)
                )
                try:
                    await execution.close_stdin()
                    result = await execution.collect()
                except asyncio.CancelledError:
                    with suppress(AgentBoxError, TimeoutError):
                        await asyncio.wait_for(execution.cancel(), 5)
                    execution.disconnect()
                    raise
            except AgentBoxError as exc:
                if exc.code in ("StaleLease", "NotFound"):
                    self.closed = True
                if exc.code == "Timeout":
                    raise TimeoutError from exc
                raise
            return _Result(
                result.code,
                result.stdout.decode(errors="replace"),
                result.stderr.decode(errors="replace"),
            )

    async def park(self) -> ParkedSession | None:
        async with self.lock:
            if self.closed:
                return None
            try:
                receipt = await self.session.park_with_receipt(
                    request_id="park/" + self.session.agent.id
                )
            except AgentBoxError as exc:
                if exc.code not in ("StaleLease", "NotFound"):
                    raise
                receipt = None
            self.closed = True
            return receipt

    async def stop(self):
        async with self.lock:
            if self.closed:
                return
            agent = self.session.agent
            try:
                await self.session.stop()
            except AgentBoxError as exc:
                if exc.code not in ("CleanupPending", "StaleLease", "NotFound"):
                    raise
            if agent.batch_id:
                await agent.group.wait_reclaimed(agent.batch_id)
            self.closed = True


class _View(BoxliteBox):
    """Expose whether this checkout resumed an existing VM."""

    def __init__(self, guest: _Guest, run):
        self.guest = guest
        self.resumed = guest.session.resumed
        super().__init__(guest.session.agent.id, guest, run)

    @property
    def is_closed(self):
        return (
            self.guest.closed
            or self.guest.session.agent.expires_ms <= int(time.time() * 1000)
            or super().is_closed
        )


def _thread(scope: _Scope) -> str:
    # Never persist a raw application user/thread label in the service.
    encoded = json.dumps(scope, ensure_ascii=True, separators=(",", ":")).encode()
    return "deerflow-" + hashlib.sha256(encoded).hexdigest()


class AgentBoxProvider(SandboxProvider):
    """One caller-provisioned Group per authenticated application user.

    Pass the provider to DeerFlow's set_sandbox_provider(). Use its execution
    lease manager to count holders. Only the final release parks the VM.
    """

    supports_isolated_bash = True
    needs_upload_permission_adjustment = False

    def __init__(
        self,
        groups: Mapping[str, Group],
        *,
        image: str | None = None,
        vcpus: int = 1,
        guest_memory: str | int = 512,
        idle_s: int = 120,
        lease_s: int = 900,
        allow_dev: bool = False,
    ):
        self._groups = dict(groups)
        if not self._groups or any(
            type(user) is not str or not user or not isinstance(group, Group)
            for user, group in self._groups.items()
        ):
            raise ValueError("expected a nonempty user-to-Group mapping")
        if len({g.id for g in self._groups.values()}) != len(self._groups):
            raise ValueError("one distinct Group per user is required")
        if not all(type(s) is int and 1 <= s <= 3600 for s in (idle_s, lease_s)):
            raise ValueError("invalid session duration")
        self._shape = image, vcpus, guest_memory
        self._lease = dict(idle_s=idle_s, lease_s=lease_s)
        if type(allow_dev) is not bool:
            raise ValueError("allow_dev must be a boolean")
        self._allow_dev = allow_dev
        self._guards = {user: asyncio.Lock() for user in self._groups}
        self._index = threading.RLock()
        self._active: dict[str, tuple[_Scope, _View]] = {}
        self._by_scope: dict[_Scope, str] = {}
        self._parked: dict[_Scope, ParkedSession] = {}
        self._closing = False
        self._shutdown = threading.Lock()
        self._done = False
        self._io = _Bridge()

    def sandbox_network_mode(self):
        return "isolated"

    def _scope(self, user, thread) -> _Scope:
        if type(user) is not str or user not in self._groups:
            raise PermissionError("no configured AgentBox Group for this user")
        if type(thread) is not str or not thread:
            raise ValueError("a thread ID is required")
        return user, thread

    def _run(self, task, *, timeout=None):
        # _Guest.exec owns the deadline so a timeout also cancels the guest command.
        return self._io.run(task)

    def get(self, sandbox_id):
        with self._index:
            current = self._active.get(sandbox_id)
            return current[1] if current and not current[1].is_closed else None

    def get_scoped(self, sandbox_id, *, thread_id, user_id):
        with self._index:
            current = self._active.get(sandbox_id)
            if current and current[0] == (user_id, thread_id):
                return self.get(sandbox_id)
            return None

    async def _open(self, scope, *, existing=False):
        group = self._groups[scope[0]]
        info = await group._client.info()
        require_capability(info, "park_receipts")
        if not self._allow_dev and (
            info.get("dev") is not False
            or info.get("enforced") is not True
            or info.get("accel") != "kvm"
        ):
            raise SandboxRuntimeError("expected an enforced Linux KVM host")
        choice = select_profile(info, *self._shape)
        session = await group.open_session(
            _thread(scope),
            image=choice["image"],
            vcpus=choice["vcpus"],
            guest_memory=choice["guest_memory_mib"],
            require_existing=existing,
            **self._lease,
        )
        guest = _Guest(session)
        self._parked.pop(scope, None)
        if not session.resumed:
            try:
                made = await guest.exec("mkdir", "-p", *_DIRS)
                ready = await guest.exec("test", "-d", "/mnt/user-data/workspace")
                if made.exit_code or ready.exit_code:
                    raise SandboxRuntimeError("guest lacks the DeerFlow directories")
            except BaseException:
                await guest.stop()
                raise
        return guest

    def _remove(self, scope):
        with self._index:
            sandbox_id = self._by_scope.pop(scope, None)
            if sandbox_id is not None:
                self._active.pop(sandbox_id, None)

    async def _acquire(self, scope):
        async with self._guards[scope[0]]:
            if self._closing:
                raise SandboxRuntimeError("provider is shutting down")
            previous = self.get(self._by_scope.get(scope))
            if previous is not None:
                return previous.id
            self._remove(scope)
            guest = await self._open(scope)
            try:
                if self._closing:
                    raise SandboxRuntimeError("provider is shutting down")
                view = _View(guest, self._run)
            except BaseException:
                await guest.stop()
                raise
            with self._index:
                self._active[view.id] = (scope, view)
                self._by_scope[scope] = view.id
            return view.id

    def acquire(self, thread_id=None, *, user_id=None):
        scope = self._scope(user_id, uuid4().hex if thread_id is None else thread_id)
        try:
            return self._io.run(self._acquire(scope))
        except AgentBoxError as exc:
            if exc.code == "CapacityExceeded":
                raise SandboxCapacityExceededError() from exc
            raise

    async def _release(self, sandbox_id, scope):
        async with self._guards[scope[0]]:
            if self._by_scope.get(scope) != sandbox_id:
                return
            guest = self._active[sandbox_id][1].guest
            ticket = await guest.park()
            self._remove(scope)
            if ticket:
                now = int(time.time() * 1000)
                self._parked = {k: v for k, v in self._parked.items() if v.retained_until_ms > now}
                self._parked[scope] = ticket

    def release(self, sandbox_id):
        with self._index:
            current = self._active.get(sandbox_id)
        if current:
            self._io.run(self._release(sandbox_id, current[0]))

    async def _discard(self, scope):
        receipt = self._parked.get(scope)
        if receipt is not None:
            if await receipt.discard(request_id="discard/" + receipt.generation):
                await receipt.group.wait_reclaimed(receipt.batch_id)
            self._parked.pop(scope, None)

    async def _delete(self, scope, filename):
        async with self._guards[scope[0]]:
            if self._closing:
                raise SandboxRuntimeError("provider is shutting down")
            if scope in self._by_scope:
                raise SandboxRuntimeError("release the active thread before deletion")
            # A deletion from the gateway addresses the thread, even after a
            # provider restart. Never create a cold VM just to delete a file.
            try:
                guest = await self._open(scope, existing=True)
            except AgentBoxError as exc:
                if exc.code != "SessionGone":
                    raise
                await self._discard(scope)
                return
            if filename is None:
                await guest.stop()
                return
            try:
                result = await guest.exec("rm", "-f", "--", "/mnt/user-data/uploads/" + filename)
                if result.exit_code:
                    raise SandboxRuntimeError("could not delete upload")
            finally:
                # A failed removal must preserve the other files in this
                # session. Keep it parked even when reporting the error.
                try:
                    receipt = await guest.park()
                    if receipt:
                        self._parked[scope] = receipt
                except BaseException:
                    # Preserve the handle for an explicit shutdown retry.
                    view = _View(guest, self._run)
                    with self._index:
                        self._active[view.id] = (scope, view)
                        self._by_scope[scope] = view.id
                    raise

    def delete_thread_storage(self, thread_id, *, user_id):
        self._io.run(self._delete(self._scope(user_id, thread_id), None))

    def delete_thread_upload(self, thread_id, filename, *, user_id):
        if (
            not isinstance(filename, str)
            or filename in ("", ".", "..")
            or any(c in filename for c in ("/", "\\", "\0"))
        ):
            raise ValueError("expected an upload filename")
        self._io.run(self._delete(self._scope(user_id, thread_id), filename))

    async def _drain_user(self, user):
        async with self._guards[user]:
            for scope, sandbox_id in list(self._by_scope.items()):
                if scope[0] == user:
                    await self._active[sandbox_id][1].guest.stop()
                    self._remove(scope)
            for scope in list(self._parked):
                if scope[0] == user:
                    await self._discard(scope)

    async def _drain(self):
        results = await asyncio.gather(
            *(self._drain_user(user) for user in self._groups), return_exceptions=True
        )
        for result in results:
            if isinstance(result, BaseException):
                raise result

    def shutdown(self):
        with self._shutdown:
            if self._done:
                return
            self._closing = True
            # On failure the loop and outstanding receipts stay available for retry.
            self._io.run(self._drain())
            self._io.close()
            self._done = True

    def reset(self):
        self.shutdown()
