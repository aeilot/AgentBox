import asyncio
import sys
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "sdk/python"))
from agentbox.sync import _Bridge  # noqa: E402


class BlockingTest(unittest.TestCase):
    def test_close_drains_an_inflight_request(self):
        bridge = _Bridge()
        self.addCleanup(bridge.close)
        entered = threading.Event()
        go = asyncio.Event()

        async def operation():
            with self.assertRaisesRegex(RuntimeError, "own loop"):
                bridge.run(asyncio.sleep(0))
            entered.set()
            await asyncio.wait_for(go.wait(), 5)
            return "complete"

        with ThreadPoolExecutor(3) as workers:
            pending = workers.submit(bridge.run, operation())
            self.assertTrue(entered.wait(5))
            closers = [workers.submit(bridge.close) for _ in range(2)]
            bridge._loop.call_soon_threadsafe(go.set)
            self.assertEqual(pending.result(timeout=8), "complete")
            for call in closers:
                call.result(timeout=5)
            self.assertFalse(bridge._thread.is_alive())
            with self.assertRaisesRegex(RuntimeError, "closed"):
                bridge.run(asyncio.sleep(0))
