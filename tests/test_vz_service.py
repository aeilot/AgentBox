"""Exercise the log clock conversion with synthetic records. No system log access."""

import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
from report_vz_service import (  # noqa: E402
    MARKERS,
    SERVICE,
    align,
    group_events,
    join,
    mean_windows,
    summarize,
)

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


# One launch at 24 MHz: requested, submitted, returned, callback, resumed.
BASE = 10**15
CLOCK = (BASE - 480, BASE, BASE + 12000, BASE + 240000, BASE + 240480, 125, 3)
STAGES = dict(
    FrameworkDispatch=20, FrameworkSubmit=500, FrameworkContinuation=20, FrameworkStart=10040
)


class OneLaunch(unittest.TestCase):
    def test_worker_and_service_share_one_clock(self):
        row = join(records(), CLOCK, STAGES)
        self.assertEqual(
            row["worker_ms"],
            dict(requested=-0.02, submitted=0, returned=0.5, callback=10, resumed=10.02),
        )
        self.assertEqual(row["service_ms"], dict(zip(MARKERS[:-1], range(1, 10), strict=True)))
        out = summarize([row, row])
        self.assertEqual(
            out["worker_segments_ms"],
            dict(dispatch=0.02, submit=0.5, callback_wait=9.5, continuation=0.02),
        )
        # The service marks lie inside the wait. They never extend the total.
        self.assertEqual(out["worker_total_ms"], 10.04)
        self.assertEqual(sum(out["service_windows_ms"].values()), 10)
        self.assertEqual(out["service_windows_ms"]["callback"], 1)

    def test_reject_bad_clocks_and_open_sums(self):
        events = records()
        for clock in (
            CLOCK[:-1],
            (CLOCK[1] + 1, *CLOCK[1:]),
            (*CLOCK[:2], CLOCK[3], CLOCK[2], *CLOCK[4:]),
            (*CLOCK[:3], CLOCK[4], CLOCK[3], *CLOCK[5:]),
            (*CLOCK[:5], 0, 3),
            (*CLOCK[:5], 125, 6),  # wrong timebase, disagrees with the stage timers
        ):
            with self.subTest(clock=clock), self.assertRaises(ValueError):
                join(events, clock, STAGES)
        for name, value in (
            ("FrameworkStart", 12000),
            ("FrameworkSubmit", 900),
            ("FrameworkDispatch", True),
        ):
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, "stage"):
                join(events, CLOCK, {**STAGES, name: value})
        with self.assertRaisesRegex(ValueError, "stage"):
            join(events, CLOCK, {k: v for k, v in STAGES.items() if k != "FrameworkSubmit"})

    def test_never_join_marks_from_another_launch(self):
        later = tuple(t + 10**9 for t in CLOCK[:5]) + CLOCK[5:]
        with self.assertRaisesRegex(ValueError, "missing"):
            join(records(), later, STAGES)
        with self.assertRaisesRegex(ValueError, "ambiguous"):
            join(records() + records()[2:3], CLOCK, STAGES)

    def test_group_by_process_and_refuse_an_unreadable_log(self):
        def line(pid, event):
            return json.dumps(dict(event, processID=pid))

        events = records()
        text = "\n".join(
            ["Filtering the log data", *(line(7, e) for e in events), line(9, events[0])]
        )
        self.assertEqual([len(v) for v in group_events(text, [7]).values()], [9])
        with self.assertRaisesRegex(ValueError, "no log"):
            group_events(text, [7, 8])
        with self.assertRaisesRegex(ValueError, "no log"):
            group_events("log: Could not open local log store", [7])
        with self.assertRaisesRegex(ValueError, "log record"):
            group_events('{"processID":7', [7])

    def test_export_drops_everything_but_relative_times(self):
        secret = "/Users/someone/secret token=abc"
        events = [
            dict(e, processID=4242, userID=501, processImagePath=secret, backtrace=secret)
            for e in records()
        ]
        events[2]["eventMessage"] = secret
        text = json.dumps(join(events, CLOCK, STAGES))
        for leaked in ("secret", "4242", "Users", str(BASE), "501", "com.apple"):
            self.assertNotIn(leaked, text)

    def test_refuse_edited_or_partial_rows(self):
        row = join(records(), CLOCK, STAGES)
        for bad in (
            {**row, "pid": 1},
            {**row, "worker_ms": {**row["worker_ms"], "returned": 11}},
            {**row, "worker_ms": {**row["worker_ms"], "requested": 1}},
            {**row, "service_ms": {**row["service_ms"], "second_xpc": 10.5}},
            {**row, "stages_us": {**STAGES, "FrameworkStart": 20000}},
        ):
            with self.assertRaises(ValueError):
                summarize([row, bad])
        with self.assertRaisesRegex(ValueError, "empty"):
            summarize([])
