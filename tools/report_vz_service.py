"""Reduce Mac unified log records to ordered VZ service time intervals.

The labels describe observed event boundaries. No event claims exclusive
ownership of the intervening CPU time. Never retain a log message or PID.
"""

import json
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
# The worker stamps these on the same clock as the unified log.
BOUNDS = ("requested", "submitted", "returned", "callback", "resumed")
SEGMENTS = dict(
    dispatch=("requested", "submitted", "FrameworkDispatch"),
    submit=("submitted", "returned", "FrameworkSubmit"),
    callback_wait=("returned", "callback", None),
    continuation=("callback", "resumed", "FrameworkContinuation"),
)
STAGES = {"FrameworkStart", *(stage for *_, stage in SEGMENTS.values() if stage)}
# The production timers read another clock a few instructions away and
# truncate to microseconds. A preempted thread can separate the two reads.
CLOSURE_MS = 0.1


def group_events(text, pids):
    """Split one `log show` export by process. Fail when a launch left no trace."""
    data = {pid: [] for pid in pids}
    for line in text.splitlines():
        if not line.startswith("{"):
            continue
        try:
            event = json.loads(line)
        except ValueError as error:
            raise ValueError("truncated log record") from error
        if (pid := event.get("processID")) in data:
            data[pid].append(event)
    require(all(data.values()), "no log records for a launch. Check log access")
    return data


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


def check_worker(times, stages):
    """The four segments must be ordered and agree with the production timers."""
    require(
        set(times) == set(BOUNDS)
        and all(type(t) in (int, float) and isfinite(t) for t in times.values())
        and times["submitted"] == 0
        and times["requested"] <= 0 < times["returned"] < times["callback"] <= times["resumed"],
        "invalid worker timeline",
    )
    require(
        set(stages) == STAGES and all(type(t) is int and t >= 0 for t in stages.values()),
        "invalid stage timers",
    )
    spans = {name: times[b] - times[a] for name, (a, b, _) in SEGMENTS.items()}
    outer = stages["FrameworkStart"] / 1000
    checks = [(sum(spans.values()), outer)]
    checks += [(spans[k], stages[s] / 1000) for k, (*_, s) in SEGMENTS.items() if s]
    require(
        all(abs(a - b) <= CLOSURE_MS for a, b in checks),
        "worker clock disagrees with the stage timers",
    )
    return spans


def join(events, clock, stages):
    """One launch: the worker boundaries and, separately, the service marks inside them."""
    require(
        len(clock) == 7 and all(type(t) is int and t > 0 for t in clock), "invalid worker clock"
    )
    *ticks, numer, denom = clock
    service = align(events, (ticks[1], ticks[3], numer, denom))
    times = {
        name: round((tick - ticks[1]) * numer / denom / 1e6, 5)
        for name, tick in zip(BOUNDS, ticks, strict=True)
    }
    require(service.pop("callback") == times["callback"], "callback clocks differ")
    check_worker(times, stages)
    return dict(worker_ms=times, service_ms=service, stages_us=dict(stages))


def summarize(samples):
    """Means over launches. Service windows overlay the worker time. Never add the two."""
    require(samples, "empty launch trace")
    spans, services = [], []
    for row in samples:
        require(set(row) == {"worker_ms", "service_ms", "stages_us"}, "unexpected launch fields")
        spans.append(check_worker(row["worker_ms"], row["stages_us"]))
        services.append(dict(row["service_ms"], callback=row["worker_ms"]["callback"]))
    return dict(
        launches=len(samples),
        worker_segments_ms={k: round(mean(s[k] for s in spans), 5) for k in SEGMENTS},
        worker_total_ms=round(mean(sum(s.values()) for s in spans), 5),
        service_windows_ms=mean_windows(services),
    )
