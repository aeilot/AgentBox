"""Verify the guest command envelope without accessing devices or starting PID 1."""

import json
import unittest
from unittest.mock import Mock, patch

from guest.guest import Supervisor


class GuestScope(unittest.TestCase):
    def setUp(self):
        self.worker = Supervisor.__new__(Supervisor)
        self.worker.epoch = "2" * 32
        self.worker.execution = "1" * 32
        self.worker.proc = None
        self.worker.launch = Mock()
        self.command = {
            "epoch": self.worker.epoch,
            "execution": "3" * 32,
            "body": {"op": "exec", "argv": ["id"]},
        }

    def test_epoch_and_execution_are_both_required(self):
        for change in (
            {"epoch": "4" * 32},
            {"execution": None},
            {"execution": "Z" * 32},
            {"execution": self.worker.execution},
            {"execution": "5" * 31},
            {"execution": ["5"] * 32},
        ):
            with self.subTest(field=change), self.assertRaises(ValueError):
                self.worker.handle(self.command | change)
        self.worker.launch.assert_not_called()
        self.worker.handle(self.command)
        self.worker.launch.assert_called_once_with(["id"])
        with self.assertRaises(ValueError):
            self.worker.handle(self.command)
        self.worker.launch.assert_called_once()

    def test_old_stdin_cannot_affect_next_command(self):
        self.worker.proc = object()
        for op in ("stdin", "eof", "cancel"):
            with self.subTest(op=op), self.assertRaisesRegex(ValueError, "stale command"):
                self.worker.handle(self.command | {"body": {"op": op}})
        self.worker.proc = None
        self.worker.handle(
            self.command | {"execution": self.worker.execution, "body": {"op": "eof"}}
        )
        self.worker.launch.assert_not_called()

    def test_second_verification_and_dirty_baseline_are_rejected(self):
        verify = {"op": "verify", "challenge": "6" * 32}
        with self.assertRaisesRegex(ValueError, "verification epoch"):
            self.worker.handle(verify)
        self.worker.epoch = None
        self.worker.fresh = False
        with self.assertRaisesRegex(ValueError, "unexpected state"):
            self.worker.handle(verify)
        with self.assertRaisesRegex(ValueError, "stale generation"):
            self.worker.handle(self.command)

    def test_receipts_include_both_scopes(self):
        self.worker.channel = 99
        frames = []

        def capture(fd, data):
            self.assertEqual(fd, 99)
            frames.append(json.loads(bytes(data)))
            return len(data)

        with patch("guest.guest.os.write", side_effect=capture):
            self.worker.send("exit", code=0)
            self.worker.execution = None
            with self.assertRaisesRegex(ValueError, "missing execution scope"):
                self.worker.send("exit", code=0)
        self.assertEqual(
            frames,
            [{"epoch": "2" * 32, "execution": "1" * 32, "body": {"event": "exit", "code": 0}}],
        )
