"""Pure Python contract tests. Integration suites in this directory cover real guest execution."""

import asyncio
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "sdk/python"))

from agentbox import Agent, AgentBoxError, Execution  # noqa: E402
from agentbox.group import memory_mib, select_profile  # noqa: E402
from agentbox.orchestration import _frames, _source, bind  # noqa: E402
from agentbox.transport import MAX_FRAME, encode_frame, receive  # noqa: E402


class IsolationProfile(unittest.TestCase):
    def test_exact_role_and_ambiguity(self):
        primary = dict(image="primary", vcpus=1, guest_memory_mib=512, network="none")
        nested = dict(primary, image="tool", isolation="container", guest_memory_mib=1024)
        info = dict(image="primary", profiles=[nested, primary])
        self.assertEqual(select_profile(info, None, None, None), primary)
        self.assertEqual(select_profile(info, None, None, None, isolation="container"), nested)
        for role in ("gvisor", "microvm", "shared"):
            with self.assertRaises(AgentBoxError):
                select_profile(info, "tool", 1, 1024, isolation=role)
        info["profiles"].append(dict(nested, image="second"))
        with self.assertRaises(AgentBoxError):
            select_profile(info, None, None, None, isolation="container")
        self.assertEqual(select_profile(info, "tool", 1, "1GiB", isolation="container"), nested)
        with self.assertRaises(AgentBoxError):
            select_profile(
                {"image": "stock", "slot_memory_mib": 768}, None, None, None, isolation="gvisor"
            )


class Writer:
    def __init__(self):
        self.data = bytearray()
        self.closed = False

    def write(self, data):
        self.data.extend(data)

    def close(self):
        self.closed = True

    def is_closing(self):
        return self.closed

    async def drain(self):
        pass

    async def wait_closed(self):
        pass


class Transport(unittest.IsolatedAsyncioTestCase):
    async def test_eof_racing_known_terminal_result(self):
        class FastExit(Writer):
            async def drain(self):
                raise BrokenPipeError

        for kind in ("exit", "failed", "missing"):
            reader = asyncio.StreamReader()
            if kind == "failed":
                reader.feed_data(
                    encode_frame(
                        dict(
                            event=kind, error=dict(code="InvalidInput", message="directory missing")
                        )
                    )
                )
            elif kind == "exit":
                reader.feed_data(encode_frame(dict(event=kind, code=17)))
            reader.feed_eof()
            command = Execution("test", reader, FastExit())
            if kind == "exit":
                await command.close_stdin()
                self.assertEqual(await command.wait(), 17)
            else:
                with self.assertRaises(AgentBoxError) as error:
                    await command.close_stdin()
                    await command.wait()
                self.assertEqual(
                    error.exception.code, "InvalidInput" if kind == "failed" else "OutcomeUnknown"
                )

    async def test_exec_wire_and_unsupported_context(self):
        async def start(command, request_id):
            reader = asyncio.StreamReader()
            reader.feed_data(encode_frame({"event": "exit", "code": 0}))
            return {"execution": "e"}, reader, Writer()

        client = SimpleNamespace(
            info=AsyncMock(return_value={}), _begin=AsyncMock(side_effect=start)
        )
        agent = Agent(SimpleNamespace(id="g", _client=client), "a", "name", 0, None)
        self.assertEqual((await agent.run(["id"], env={}, request_id="stable")).code, 0)
        original = dict(op="exec", group="g", agent="a", argv=["id"], timeout_s=60)
        client._begin.assert_awaited_once_with(original, "stable")
        client.info.assert_not_called()
        with self.assertRaises(AgentBoxError) as rejected:
            await agent.exec(["id"], cwd="/workspace")
        self.assertEqual(rejected.exception.code, "Unsupported")
        client._begin.assert_awaited_once()
        client.info.return_value = {"capabilities": {"exec_context": 1}}
        ctx = {"cwd": "/workspace/src", "env": {"COLOR": "blue"}}
        self.assertEqual((await agent.run(["id"], **ctx, request_id="ctx")).code, 0)
        client._begin.assert_awaited_with(original | {"context": ctx}, "ctx")

    async def test_env_is_a_string_mapping_without_coercion(self):
        agent = Agent(SimpleNamespace(id="g"), "a", "name", 0, None)
        for env in ({1: "red"}, {"COLOR": 1}, [("KEY", "value")], "", False):
            with self.subTest(env=env), self.assertRaises(TypeError):
                await agent.exec(["id"], env=env)

    def test_memory(self):
        for value in [0, -5, "512MB", "1.5GiB", False]:
            with self.assertRaises(ValueError):
                memory_mib(value)
        self.assertEqual(memory_mib("2GiB"), 2048)
        self.assertEqual(memory_mib(512), 512)

    async def test_frame_limit_and_missing_newline(self):
        with self.assertRaises(AgentBoxError):
            encode_frame({"bad": "z" * MAX_FRAME})
        reader = asyncio.StreamReader()
        reader.feed_data(b'{"ok":{}}')
        reader.feed_eof()
        with self.assertRaises(AgentBoxError) as error:
            await receive(reader)
        self.assertEqual(error.exception.code, "OutcomeUnknown")

    async def test_concurrent_collection_and_stream_closure(self):
        reader, writer = asyncio.StreamReader(), Writer()
        stream = Execution("test", reader, writer)
        await stream.write(b"a\x00")
        await stream.close_stdin()
        self.assertEqual(writer.data, b'{"op":"stdin","data":"YQA="}\n{"op":"eof"}\n')
        with self.assertRaises(AgentBoxError):
            await stream.write(b"late")
        for frame in (
            dict(event="stdout", data="AP8="),
            dict(event="stderr", data="YQ=="),
            dict(event="exit", code=19),
        ):
            reader.feed_data(encode_frame(frame))
        reader.feed_eof()
        result = await stream.collect()
        self.assertEqual((result.stdout, result.stderr, result.code), (b"\0\xff", b"a", 19))
        self.assertTrue(writer.closed)

    async def test_incomplete_output(self):
        for data in [
            b"",
            b'{"event":"stdout","data":"YQ=="}\n',
            b'{"event":"stdout","data":"???"}\n',
        ]:
            reader = asyncio.StreamReader()
            reader.feed_data(data)
            reader.feed_eof()
            stream = Execution("test", reader, Writer())
            with self.assertRaises(AgentBoxError) as error:
                await stream.wait()
            self.assertEqual(error.exception.code, "OutcomeUnknown")
            with self.assertRaises(AgentBoxError):
                await stream.stdout.read()


async def blocks(parts):
    for part in parts:
        yield part


class Routing(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.agents = [
            SimpleNamespace(
                group=SimpleNamespace(id="a"),
                id=name,
                batch_id="batch",
                name=name,
                stop=AsyncMock(),
            )
            for name in ("coder", "reviewer", "tester")
        ]
        self.p = bind(
            self.agents,
            requests={("coder", "reviewer"), ("reviewer", "tester")},
            events={("coder", "done"): ("reviewer", "tester")},
        )
        for role in self.p.roles:
            role._ready.set()
            role._handler = True
            role._send = AsyncMock()
        self.coder, self.reviewer, self.tester = self.p.roles

    async def test_fragments_and_malformed_frames(self):
        frames = [f async for f in _frames(blocks([b'{"ki', b'nd":"ready"}\n']))]
        self.assertEqual(frames, [{"kind": "ready"}])
        for line in [
            b'{"kind":"ready"}',
            b'{"kind":"bad","kind":"ready"}\n',
            b'{"kind":"publish","data":NaN}\n',
            b"a" * 131073,
            b"[]\n",
        ]:
            with self.assertRaises(ValueError):
                _ = [f async for f in _frames(blocks([line]))]

    def test_batch_and_closure(self):
        self.agents[-1].batch_id = "other"
        with self.assertRaises(ValueError):
            bind(self.agents, requests=set(), events={})
        captured = 42

        def handler():
            return captured

        with self.assertRaises(TypeError):
            _source(handler)

    async def test_no_guest_selected_sender_or_route(self):
        async with self.p:
            with self.assertRaises(PermissionError):
                await self.p.route(self.coder, dict(kind="request", target="tester", data={}))
            with self.assertRaises(PermissionError):
                await self.p.route(self.reviewer, dict(kind="publish", name="done", data={}))
            with self.assertRaises(ValueError):
                await self.p.route(
                    self.coder, dict(kind="request", target="reviewer", sender="other", data={})
                )
            await self.p.route(self.coder, dict(kind="request", target="reviewer", data={}))
            request = self.reviewer._send.await_args.kwargs
            self.assertEqual(request["sender"], "coder")
            reply = dict(kind="response", id=request["id"], data={"ok": True})
            with self.assertRaises(PermissionError):
                await self.p.route(self.tester, reply)
            await self.p.route(self.reviewer, reply)
            with self.assertRaises(PermissionError):
                await self.p.route(self.reviewer, reply)
            await self.p.route(self.coder, dict(kind="publish", name="done", data={"ok": True}))
            self.assertEqual(await self.p.outcome("coder", "done"), {"ok": True})
            with self.assertRaises(PermissionError):
                await self.p.route(self.coder, dict(kind="publish", name="done", data={}))
        for agent in self.agents:
            agent.stop.assert_awaited_once()

    async def test_timeout_and_cancel_cleanup(self):
        self.p._timeout = 0.01
        with self.assertRaises(TimeoutError):
            async with self.p:
                await self.p.route(self.coder, dict(kind="request", target="reviewer", data={}))
                await self.p.outcome("coder", "done", timeout_s=1)
        for agent in self.agents:
            agent.stop.assert_awaited_once()

    async def test_cancellation_revokes_every_role(self):
        async def action():
            async with self.p:
                await asyncio.Event().wait()

        pending = asyncio.create_task(action())
        await asyncio.sleep(0)
        pending.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await pending
        for agent in self.agents:
            agent.stop.assert_awaited_once()


if __name__ == "__main__":
    unittest.main()
