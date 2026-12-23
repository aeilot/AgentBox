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
        self.worker.pending = bytearray()
        self.worker.output = set()
        self.worker.buffer = bytearray()
        self.worker.quiesced = False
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

    def test_quiesce_drains_late_input_and_permanently_closes_the_epoch(self):
        request = {"op": "quiesce", "epoch": self.worker.epoch, "nonce": "5" * 32}
        self.worker.send = Mock()
        self.worker.handle(
            self.command | {"execution": self.worker.execution, "body": {"op": "eof"}}
        )
        for change in ({"epoch": "1" * 32}, {"nonce": "bad"}, {"extra": "unexpected"}):
            with self.assertRaisesRegex(ValueError, "invalid quiesce"):
                self.worker.handle(request | change)
        for name in ("proc", "pending", "output", "buffer"):
            with (
                patch.object(self.worker, name, object()),
                self.assertRaisesRegex(ValueError, "still busy"),
            ):
                self.worker.handle(request)
        self.worker.send.assert_not_called()
        self.worker.handle(request)
        self.worker.send.assert_called_once_with(
            "quiesced", epoch=self.worker.epoch, nonce=request["nonce"]
        )
        for frame in (request, self.command, {"op": "verify"}):
            with self.assertRaisesRegex(ValueError, "already quiesced"):
                self.worker.handle(frame)
        self.worker.launch.assert_not_called()

    def test_idle_lease_can_quiesce_before_first_command(self):
        self.worker.execution = None
        self.worker.channel = 99
        request = {"op": "quiesce", "epoch": self.worker.epoch, "nonce": "5" * 32}
        with patch("guest.guest.os.write", side_effect=lambda _, data: len(data)) as write:
            self.worker.handle(request)
            self.assertEqual(
                json.loads(bytes(write.call_args.args[1])),
                {"event": "quiesced", "epoch": self.worker.epoch, "nonce": request["nonce"]},
            )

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
