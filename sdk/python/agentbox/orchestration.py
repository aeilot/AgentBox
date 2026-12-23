"""Bounded, application-local request routing for a single batch of exclusive leases.

Only host-provided function source flows into the guest. Guest replies are JSON
data and are never unpickled or evaluated by the host.
"""

import ast
import asyncio
import inspect
import json
import logging
import math
from uuid import uuid4

from .group import Agent

_LOG = logging.getLogger(__name__)
_LIMIT = 128 * 1024
_MAX_MESSAGES = 1024


def _source(func):
    if not inspect.isfunction(func) or inspect.iscoroutinefunction(func) or func.__closure__:
        raise TypeError("role handlers must be synchronous, self-contained Python functions")
    source = inspect.getsource(func)
    # Keep zero-indented lines in multiline string literals exactly as written.
    if source[0].isspace():
        body = ast.parse("if True:\n" + source).body[0].body
    else:
        body = ast.parse(source).body
    if len(body) != 1 or not isinstance(body[0], ast.FunctionDef) or body[0].name != func.__name__:
        raise TypeError("one source-backed function required")
    node = body[0]
    node.decorator_list = []
    return {"name": node.name, "source": ast.unparse(node)}


def _object(items):
    if len(items) != len(dict(items)):
        raise ValueError("duplicate message key")
    return dict(items)


def _invalid_constant(_):
    raise ValueError("non-finite number")


async def _frames(stdout):
    pending = bytearray()
    count = 0
    async for block in stdout:
        pending.extend(block)
        while b"\n" in pending:
            raw, _, pending = pending.partition(b"\n")
            count += 1
            if len(raw) > _LIMIT or count > _MAX_MESSAGES:
                raise ValueError("role exceeded its message budget")
            msg = json.loads(raw, object_pairs_hook=_object, parse_constant=_invalid_constant)
            if not isinstance(msg, dict) or not isinstance(msg.get("kind"), str):
                raise ValueError("invalid role frame")
            yield msg
        if len(pending) > _LIMIT:
            raise ValueError("role frame too large")
    if pending:
        raise ValueError("truncated role frame")


class Role:
    def __init__(self, pipeline, agent):
        self._pipeline = pipeline
        self._agent = agent
        self.name = agent.name
        self._task = self._handler = None
        self._events = {}
        self._exec = self._monitor = None
        self._ready = asyncio.Event()

    def _install(self, current, func):
        if self._exec or current is not None:
            raise ValueError("handler already registered or role started")
        return _source(func)

    def on_message(self, func):
        self._handler = self._install(self._handler, func)
        return func

    def on_event(self, name):
        def decorate(func):
            self._events[name] = self._install(self._events.get(name), func)
            return func

        return decorate

    def task(self, func):
        self._task = self._install(self._task, func)
        return func

    async def run(self):
        if self._exec or self._pipeline.closing or bool(self._task) == bool(self._handler):
            raise ValueError("choose one task or message handler per role and start it once")
        self._exec = await self._agent.exec(
            ["python3", "-IBS", "-u", "/agentbox/agentbox_guest.py"], timeout_s=3600
        )
        await self._send(task=self._task, handler=self._handler, events=self._events)
        self._monitor = asyncio.create_task(self._read())

    async def _send(self, **values):
        encoded = json.dumps(values, separators=(",", ":"), allow_nan=False).encode()
        if len(encoded) > _LIMIT:
            raise ValueError("role message too large")
        await self._exec.write(encoded + b"\n")

    async def _logs(self):
        async for data in self._exec.stderr:
            _LOG.info("%s %r", self.name, data.decode("utf-8", "replace").rstrip())

    async def _read(self):
        logs = asyncio.create_task(self._logs())
        try:
            async for frame in _frames(self._exec.stdout):
                if not self._ready.is_set():
                    if frame != {"kind": "ready"}:
                        raise ValueError("missing role handshake")
                    self._ready.set()
                    continue
                await self._pipeline.route(self, frame)
            code = await self._exec.wait()
            await logs
            if not self._ready.is_set() or (self._handler and not self._pipeline.closing):
                raise RuntimeError(f"role {self.name} exited prematurely with {code}")
            return code
        except Exception as exc:
            self._pipeline.fail(exc)
            return -1
        finally:
            if not logs.done():
                logs.cancel()
            await asyncio.gather(logs, return_exceptions=True)

    async def wait(self):
        if not self._monitor:
            raise RuntimeError("role has not started")
        return await self._pipeline.wait_or_fail(asyncio.shield(self._monitor))


class Pipeline:
    def __init__(self, agents, requests, events, request_timeout_s):
        agents = tuple(agents)
        if not agents or len({(a.group.id, a.batch_id) for a in agents}) != 1:
            raise ValueError("roles must be from one batch")
        if any(a.batch_id is None for a in agents) or len({a.id for a in agents}) != len(agents):
            raise ValueError("one distinct lease required for each role")
        self.roles = tuple(Role(self, a) for a in agents)
        self._roles = {r.name: r for r in self.roles}
        self._requests = frozenset(requests)
        self._events = {k: tuple(v) for k, v in events.items()}
        if len(self._roles) != len(self.roles):
            raise ValueError("duplicate role name")
        for src, dst in self._requests:
            if src not in self._roles or dst not in self._roles or src == dst:
                raise ValueError("invalid request route")
        for (src, _), dst in self._events.items():
            if src not in self._roles or not set(dst) <= self._roles.keys() or src in dst:
                raise ValueError("invalid event route")
        if not math.isfinite(request_timeout_s) or not 0 < request_timeout_s <= 300:
            raise ValueError("invalid request deadline")
        self._timeout = request_timeout_s
        self._inflight = {}
        self._outcomes = {}
        self._published = {k: asyncio.Event() for k in self._events}
        self._failed = asyncio.Event()
        self._cause = None
        self.closing = False

    def fail(self, error):
        if not self._failed.is_set():
            self._cause = error
            self._failed.set()

    async def wait_or_fail(self, awaitable):
        waiting = asyncio.ensure_future(awaitable)
        failed = asyncio.create_task(self._failed.wait())
        try:
            await asyncio.wait([waiting, failed], return_when=asyncio.FIRST_COMPLETED)
            if self._cause:
                raise self._cause
            return waiting.result()
        finally:
            for task in (waiting, failed):
                if not task.done():
                    task.cancel()
            await asyncio.gather(waiting, failed, return_exceptions=True)

    async def wait_ready(self, *roles, timeout_s=30):
        if any(r not in self.roles for r in roles):
            raise ValueError("unknown role")
        async with asyncio.timeout(timeout_s):
            await self.wait_or_fail(asyncio.gather(*(r._ready.wait() for r in roles)))

    async def outcome(self, role, name, *, timeout_s=30):
        key = (role, name)
        async with asyncio.timeout(timeout_s):
            await self.wait_or_fail(self._published[key].wait())
        return self._outcomes[key]

    async def route(self, source, frame):
        """Channel identity is authoritative. No frame contains a trusted sender."""
        kind, data = frame["kind"], frame.get("data")
        if not isinstance(data, dict):
            raise ValueError("expected object payload")
        if kind == "request" and set(frame) == {"kind", "target", "data"}:
            target = frame["target"]
            if (source.name, target) not in self._requests:
                raise PermissionError("request route denied")
            dst = self._roles[target]
            if not dst._ready.is_set() or not dst._handler:
                raise RuntimeError("receiver is not ready")
            if any(
                src is source or receiver is dst or src is dst
                for src, receiver, _ in self._inflight.values()
            ):
                raise ValueError("overlapping or cyclic request")
            key = uuid4().hex
            timeout = asyncio.get_running_loop().call_later(
                self._timeout, self.fail, TimeoutError("role request expired")
            )
            self._inflight[key] = (source, dst, timeout)
            await dst._send(kind="message", id=key, sender=source.name, data=data)
        elif kind == "response" and set(frame) == {"kind", "id", "data"}:
            key = frame["id"]
            if key not in self._inflight or self._inflight[key][1] is not source:
                raise PermissionError("unknown or stale response")
            sender, _, timer = self._inflight.pop(key)
            timer.cancel()
            await sender._send(kind="reply", data=data)
        elif kind == "publish" and set(frame) == {"kind", "name", "data"}:
            key = (source.name, frame["name"])
            if key not in self._events or key in self._outcomes or self._inflight:
                raise PermissionError("unauthorized, premature or duplicate event")
            self._outcomes[key] = data
            for name in self._events[key]:
                dst = self._roles[name]
                if dst._ready.is_set() and key[1] in dst._events:
                    await dst._send(kind="event", name=key[1], data=data)
            self._published[key].set()
        else:
            raise ValueError("invalid role message")

    async def __aenter__(self):
        return self

    async def _finish(self, role, abort):
        if not role._exec or (role._monitor and role._monitor.done()):
            return
        try:
            async with asyncio.timeout(4):
                if not abort and role._handler:
                    await role._send(kind="stop")
                else:
                    await role._exec.cancel()
                if role._monitor:
                    await asyncio.shield(role._monitor)
        except Exception as error:
            if not abort:
                self.fail(error)

    async def _cleanup(self, abort):
        self.closing = True
        for _, _, timer in self._inflight.values():
            timer.cancel()
        try:
            await asyncio.gather(*(self._finish(role, abort) for role in self.roles))
        finally:
            results = await asyncio.gather(
                *(r._agent.stop() for r in self.roles), return_exceptions=True
            )
            monitors = [r._monitor for r in self.roles if r._monitor]
            for task in monitors:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*monitors, return_exceptions=True)
            for result in results:
                if isinstance(result, BaseException):
                    self.fail(result)

    async def __aexit__(self, exc_type, exc, tb):
        cleanup = asyncio.create_task(self._cleanup(exc is not None or self._failed.is_set()))
        try:
            await asyncio.shield(cleanup)
        except asyncio.CancelledError:
            await cleanup
            raise
        if exc is None and self._cause is not None:
            raise self._cause


def bind(agents: list[Agent], *, requests, events, request_timeout_s=30) -> Pipeline:
    return Pipeline(agents, requests, events, request_timeout_s)
