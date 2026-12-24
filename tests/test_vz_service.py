"""Exercise the log clock conversion with synthetic records. No system log access."""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
from report_vz_service import MARKERS, SERVICE, align, mean_windows  # noqa: E402

TICKS = (10**15, 10**15 + 240000, 125, 3)


def records():
    events = []
    for i, (sender, fmt) in enumerate(
        [
            ("LaunchServices", "CHECKIN:"),
            ("LaunchServices", "CHECKEDIN:"),
            ("TCC", "SEND:"),
            ("TCC", "RECV: synchronous reply"),
            ("SkyLight", "server port "),
            ("SkyLight", "New connection"),
            ("libsandbox.1.dylib", "sandbox compile:"),
            ("libxpc.dylib", ""),
            ("libxpc.dylib", ""),
        ],
        start=1,
    ):
        events.append(
            dict(
                machTimestamp=TICKS[0] + i * 24000,
                senderImagePath="/system/" + sender,
                subsystem="com.apple.xpc",
                formatString=fmt,
                eventMessage=f"discarded data name={SERVICE} more data",
            )
        )
    return events


class VZService(unittest.TestCase):
    def test_export_only_call_relative_intervals(self):
        events = records()
        events.extend(
            [
                dict(events[1], machTimestamp=TICKS[0] - 1),
                dict(events[-1], eventMessage="unrelated"),
            ]
        )
        row = align(events, TICKS)
        self.assertEqual(row, dict(zip(MARKERS, range(1, 11), strict=True)))
        self.assertEqual(
            mean_windows([row, {k: 2 * v for k, v in row.items()}]), dict.fromkeys(MARKERS, 1.5)
        )

    def test_fail_closed_on_partial_ambiguous_or_reordered_events(self):
        events = records()
        for bad in (
            events[1:],
            events[:-1],
            events + [events[-1]],
            events + [events[2]],
            [dict(events[0], machTimestamp=events[2]["machTimestamp"]), *events[1:]],
        ):
            with self.assertRaises(ValueError):
                align(bad, TICKS)
        with self.assertRaisesRegex(ValueError, "clock"):
            align(events, (*TICKS[:3], 0))
        with self.assertRaisesRegex(ValueError, "invalid service"):
            mean_windows([dict(align(events, TICKS), callback=float("inf"))])
