import struct
import sys
import unittest
import zlib
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "sdk/python"))

from agentbox import AgentBoxError  # noqa: E402
from agentbox.visual import _png  # noqa: E402


class Screenshot(unittest.TestCase):
    def test_pixel_order_and_lengths(self):
        fields = [100, 7, 2, 24, 320, 240, 0, 0, 32, 0, 32, 32, 1280, 4, 0xFF0000, 0xFF00, 0xFF]
        raw = struct.pack("!25I", *fields, *([0] * 8)) + bytes([3, 2, 1, 0]) * 320 * 240
        png = _png(raw, 320, 240)
        self.assertEqual(png[:8], b"\x89PNG\r\n\x1a\n")
        first = png.index(b"IDAT")
        (size,) = struct.unpack_from("!I", png, first - 4)
        rows = zlib.decompress(png[first + 4 : first + 4 + size])
        self.assertEqual(rows, (b"\0" + b"\x01\x02\x03" * 320) * 240)
        for broken in (b"", raw[:-1], raw + b"bad", bytes(8) + raw[8:]):
            with self.assertRaises(AgentBoxError):
                _png(broken, 320, 240)
        with self.assertRaises(AgentBoxError):
            _png(raw, 800, 600)
