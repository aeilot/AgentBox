"""Verify the guest command envelope without accessing devices or starting PID 1."""

import json
import select
import unittest
from unittest.mock import Mock, mock_open, patch

from guest.guest import HANDSHAKE_POLL_MS, PROTOCOL, Supervisor, encode


class Startup(unittest.TestCase):
    def setUp(self):
        with patch("guest.guest.port", return_value=42):
            self.worker = Supervisor()
        self.addCleanup(self.worker.events.close)
        self.worker.send = Mock()
        self.prepare = {"op": "prepare", "version": PROTOCOL}
        self.probe = {"op": "probe", "nonce": "3" * 32}
        self.verify = dict(op="verify", nonce="3" * 32, challenge="4" * 32, seed=encode(bytes(64)))

    def test_order_and_nonce(self):
        for early in (self.probe, self.verify, self.prepare | {"extra": True}):
            with self.assertRaises(ValueError):
                self.worker.handle(early)
        self.worker.send.assert_not_called()
        self.worker.handle(self.prepare)
        self.worker.send.assert_called_once_with("prepared", version=PROTOCOL)
        for wrong in (self.prepare, self.verify, self.probe | {"nonce": "bad"}):
            with self.assertRaises(ValueError):
                self.worker.handle(wrong)
        self.worker.handle(self.probe)
        self.worker.send.assert_called_with("online", nonce=self.probe["nonce"])
        with patch("builtins.open") as device:
            for wrong in (
                self.probe,
                self.verify | {"nonce": "5" * 32},
                self.verify | {"seed": ""},
            ):
                with self.assertRaises(ValueError):
                    self.worker.handle(wrong)
            device.assert_not_called()
        self.assertIsNone(self.worker.epoch)

    def test_poll_rechecks_without_replaying_any_frame(self):
        readable = [(42, select.POLLIN)]
        frames = [(json.dumps(m) + "\n").encode() for m in (self.prepare, self.probe, self.verify)]
        device = mock_open()
        device.return_value.write.return_value = 64
        with (
            patch("guest.guest.select.poll") as factory,
            patch("guest.guest.os.read", side_effect=frames) as read,
            patch("builtins.open", device),
            patch("guest.guest.fcntl.ioctl") as reseed,
            patch("guest.guest.os.listdir", return_value=[]),
            patch.object(self.worker, "identity", return_value="6" * 32),
        ):
            wait = factory.return_value.poll
            wait.side_effect = [readable, [], [], readable, [], readable]
            self.worker.handshake()
            self.assertEqual(wait.call_count, 6)
            self.assertTrue(all(c.args == (HANDSHAKE_POLL_MS,) for c in wait.call_args_list))
            self.assertEqual(read.call_count, 3)
            reseed.assert_called_once()
            device.return_value.write.assert_called_once_with(bytes(64))
        sent = self.worker.send.call_args_list
        self.assertEqual([c.args[0] for c in sent], ["ready", "prepared", "online", "verified"])
        self.assertEqual(sent[-1].kwargs["nonce"], self.verify["nonce"])
        self.assertEqual(self.worker.epoch, self.verify["challenge"])
        for repeated in (self.prepare, self.probe, self.verify):
            with self.assertRaises(ValueError):
                self.worker.handle(repeated)

    def test_unexpected_bytes_hangup_and_short_reseed_fail_closed(self):
        self.worker.buffer = b"trailing"
        with self.assertRaises(ValueError):
            self.worker.handle(self.prepare)
        self.worker.buffer = bytearray()
        with patch("guest.guest.select.poll") as factory, self.assertRaises(EOFError):
            factory.return_value.poll.return_value = [(42, select.POLLHUP | select.POLLIN)]
            self.worker.handshake()
        self.worker.handle(self.prepare)
        self.worker.handle(self.probe)
        device = mock_open()
        device.return_value.write.return_value = 63
        with patch("builtins.open", device), self.assertRaises(OSError):
            self.worker.handle(self.verify)
        self.assertIsNone(self.worker.epoch)


class GuestScope(unittest.TestCase):
    def setUp(self):
        with patch("guest.guest.port", return_value=42):
            self.worker = Supervisor()
        self.addCleanup(self.worker.events.close)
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
        self.worker.launch.assert_called_once_with(["id"], {})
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
