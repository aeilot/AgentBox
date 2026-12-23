"""Sample resources in a steady, quiescent phase. Output aggregate measurements only."""

import math
import time
from collections import defaultdict
from pathlib import Path

from lifecycle import verify_leaf


def percentiles(values):
    ordered = sorted(values)
    return {
        key: round(ordered[math.ceil(len(ordered) * p / 100) - 1], 2)
        for key, p in (("p50", 50), ("p95", 95), ("p99", 99), ("max", 100))
    }


def process(pid):
    directory = Path(f"/proc/{pid}")
    info = dict(line.split(":", 1) for line in (directory / "status").read_text().splitlines())
    return int(info["VmRSS"].split()[0]), len(list((directory / "fd").iterdir()))


def memory(leaf, sid, host):
    events = dict(line.split() for line in (leaf / "memory.events").read_text().splitlines())
    assert int(events["oom"]) == int(events["oom_kill"]) == 0
    directory = host.db / "slots" / sid
    # The VMM must not keep an attached, writable copy of the snapshot.
    assert not (directory / "vmm/state.qcow2").exists()
    return int((leaf / "memory.current").read_text()) // 1024


class Measurements:
    def __init__(self):
        self.first = {}
        self.last = {}
        self.peak = {}
        self.latency = defaultdict(list)

    def record(self, name, start):
        self.latency[name].append((time.monotonic() - start) * 1000)

    def sample(self, root, host, history):
        daemon_rss, daemon_fd = process(host.proc.pid)
        sample = {
            "daemon_rss_kib": daemon_rss,
            "daemon_fds": daemon_fd,
            "ledger_kib": sum(p.stat().st_size for p in host.db.glob("ledger.sqlite*")) // 1024,
            "shim_rss_kib": 0,
            "shim_fds": 0,
            "vmm_rss_kib": 0,
            "vmm_fds": 0,
            "slots_memory_kib": 0,
        }
        for sid, slot in history.live.items():
            pid = slot.proof["vm_pid"]
            leaf = verify_leaf(root, sid, pid)
            pids = {int(n) for n in (leaf / "cgroup.procs").read_text().splitlines()}
            assert len(pids) == 2 and pid in pids
            shim = (pids - {pid}).pop()
            for name, proc in (("shim", shim), ("vmm", pid)):
                rss, count = process(proc)
                sample[name + "_rss_kib"] += rss
                sample[name + "_fds"] += count
            sample["slots_memory_kib"] += memory(leaf, sid, host)
            baseline = host.db / "slots" / sid / "baseline.qcow2"
            assert baseline.exists() == bool(history.limit)
            if history.limit:
                assert baseline.stat().st_mode & 0o777 == 0o400
        if not self.first:
            self.first = sample
        self.last = sample
        for key, value in sample.items():
            self.peak[key] = max(self.peak.get(key, 0), value)
        # These are regression budgets for this three-slot workload. Growth
        # of the retained audit and deduplication records is reported separately.
        assert sample["daemon_fds"] <= self.first["daemon_fds"] + 8
        assert sample["daemon_rss_kib"] <= self.first["daemon_rss_kib"] + 64 * 1024
        for key in ("shim_fds", "vmm_fds"):
            assert sample[key] <= self.first[key] + 12
        assert sample["shim_rss_kib"] <= self.first["shim_rss_kib"] + 64 * 1024

    def summary(self):
        return {
            "latency_ms": {k: percentiles(v) for k, v in self.latency.items()},
            "ready_resources": {"first": self.first, "last": self.last, "peak": self.peak},
        }
