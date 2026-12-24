"""Reduce Mac unified log records to ordered VZ service time intervals.

The labels describe observed event boundaries. No event claims exclusive
ownership of the intervening CPU time. Never retain a log message or PID.
"""

from math import isfinite
from pathlib import Path
from statistics import mean

from report_apple_bench import require

SERVICE = "com.apple.Virtualization.VirtualMachine"
MARKERS = (
    "check_in",
    "checked_in",
    "tcc_send",
    "tcc_reply",
    "sky_server",
    "sky_connection",
    "sandbox_compile",
    "first_xpc",
    "second_xpc",
    "callback",
)


def marker(event):
    sender = Path(event.get("senderImagePath") or "").name
    text = event.get("formatString") or ""
    if sender == "LaunchServices":
        if text.startswith("CHECKIN:"):
            return "check_in"
        if text.startswith("CHECKEDIN:"):
            return "checked_in"
    elif sender == "TCC":
        if text.startswith("SEND:"):
            return "tcc_send"
        if text.startswith("RECV: synchronous reply"):
            return "tcc_reply"
    elif sender == "SkyLight":
        if text.startswith("server port "):
            return "sky_server"
        if "New connection" in text:
            return "sky_connection"
    elif sender == "libsandbox.1.dylib" and "sandbox compile:" in text:
        return "sandbox_compile"
    elif sender == "libxpc.dylib" and event.get("subsystem") == "com.apple.xpc":
        name = (event.get("eventMessage") or "").partition(" name=")[2].split(" ", 1)[0]
        if name == SERVICE or name.startswith(SERVICE + "."):
            return "xpc"
    return None


def align(events, ticks):
    start, end, numer, denom = ticks
    require(all(type(t) is int and t > 0 for t in ticks) and start < end, "invalid service clock")
    elapsed = {}
    for event in events:
        stamp = event.get("machTimestamp", 0)
        if type(stamp) is not int or not start <= stamp <= end:
            continue
        key = marker(event)
        if key is None:
            continue
        if key == "xpc":
            key = "second_xpc" if "first_xpc" in elapsed else "first_xpc"
        require(key not in elapsed, f"ambiguous {key} marker")
        elapsed[key] = stamp - start
    elapsed["callback"] = end - start
    require(
        set(elapsed) == set(MARKERS), f"missing VZ markers {sorted(set(MARKERS) - set(elapsed))}"
    )
    require(
        [elapsed[k] for k in MARKERS] == sorted(set(elapsed.values())) and elapsed["check_in"] > 0,
        "unexpected VZ event order",
    )
    return {k: round(elapsed[k] * numer / denom / 1e6, 5) for k in MARKERS}


def mean_windows(samples):
    """Input contains measured starts only, each zeroed at the call to VZ."""
    require(samples, "empty service trace")
    for row in samples:
        require(
            set(row) == set(MARKERS)
            and all(type(t) in (int, float) and isfinite(t) and t > 0 for t in row.values())
            and [row[k] for k in MARKERS] == sorted(set(row.values())),
            "invalid service trace",
        )
    prev = 0
    result = {}
    for key in MARKERS:
        now = mean(row[key] for row in samples)
        result[key] = round(now - prev, 5)
        prev = now
    return result
