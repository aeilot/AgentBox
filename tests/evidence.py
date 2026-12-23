"""Incremental, independent audit reader for Linux pool tests. Never writes to the ledger."""

import json
import sqlite3
import sys
from collections import Counter
from dataclasses import dataclass


@dataclass
class Reservation:
    state: str = "preparing"
    proof: dict | None = None
    last_group: str | None = None
    agent: str | None = None
    cpu: int = 0


class History:
    """Check transitions, fresh identities and a continuous meter across all handovers."""

    def __init__(self, path, limit):
        self.db = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, isolation_level=None)
        self.db.execute("PRAGMA trusted_schema=OFF")
        self.db.execute("PRAGMA query_only=ON")
        self.db.row_factory = sqlite3.Row
        self.limit = limit
        self.seq = 0
        self.live = {}
        self.events = Counter()
        self.identities = set()
        self.challenges = set()
        self.boots = set()
        self.charges = Counter()
        self.pool_cpu = 0
        self.final_cpu = 0
        self.transfers = 0
        self.finalizing = False

    def __enter__(self):
        return self

    def __exit__(self, exc_type, *_):
        try:
            if exc_type is not None:
                # Preserve the failure stage even if another Group was
                # denied first. Never print slot IDs, proofs or raw frames.
                recent = self.db.execute(
                    """SELECT seq, json_extract(details,'$.generation') AS generation,
                       json_extract(details,'$.oom_kills') AS oom_kills,
                       json_extract(details,'$.shim.failed') AS failed,
                       json_extract(details,'$.shim.stalled.stage') AS stalled,
                       json_extract(details,'$.shim.stalled.elapsed_ms') AS elapsed_ms
                       FROM audit WHERE kind='quarantine' ORDER BY seq DESC LIMIT 3"""
                )
                for row in recent:
                    print("quarantine", json.dumps(dict(row)), file=sys.stderr)
        except sqlite3.Error:
            print("quarantine history unavailable", file=sys.stderr)
        finally:
            self.db.close()

    def read(self):
        rows = self.db.execute(
            "SELECT seq,kind,details FROM audit WHERE seq>? ORDER BY seq", (self.seq,)
        )
        for seq, kind, raw in rows:
            assert seq == self.seq + 1, (seq, self.seq)
            self.seq = seq
            self.events[kind] += 1
            assert kind not in {"batch_aborted", "quarantine", "interrupted_admissions"}, (
                seq,
                kind,
            )
            data = json.loads(raw)
            if "slot" in data:
                self.record(kind, data)
        charged = self.pool_cpu + sum(self.charges.values())
        assert charged == self.final_cpu + sum(r.cpu for r in self.live.values())
        assert len(self.live) == self.events["reserve"] - self.events["destroyed"]

    def record(self, kind, data):
        sid = data["slot"]
        if kind == "reserve":
            assert sid not in self.live and len(self.live) < 3
            assert data["pooled"] and data["reusable"] == bool(self.limit)
            assert data["reserved_mib"] == 768
            self.live[sid] = Reservation()
            return
        r = self.live[sid]
        if kind in {"prepared", "reset_ok"}:
            self.verify(r, data, kind == "prepared")
        elif kind == "pool_cpu":
            assert r.state in {"ready", "retiring"} and data["cpu_start"] == r.cpu
            self.pool_cpu += self.interval(r, data)
        elif kind == "bind":
            assert r.state == "ready" and data["cpu_start"] == r.cpu
            assert data["generation"] == r.proof["generation"] and data["reserved_mib"] == 768
            if r.last_group:
                assert self.limit and r.last_group != data["group"]
                self.transfers += 1
            r.state, r.last_group, r.agent = "bound", data["group"], data["agent"]
        elif kind == "draining":
            assert r.state == "bound" and r.agent == data["agent"] and r.last_group == data["group"]
            r.state = "draining"
        elif kind == "revoked":
            assert (
                r.state == "draining" and r.agent == data["agent"] and r.last_group == data["group"]
            )
            self.charges[r.last_group] += self.interval(r, data)
            r.state = "resetting"
        elif kind == "retiring":
            assert data["from"] == r.state
            if r.state == "ready":
                assert self.finalizing and r.agent is None
            else:
                assert r.state == "resetting" and r.proof["generation"] == self.limit
            r.state = "retiring"
        elif kind == "destroyed":
            assert r.state == "retiring" and r.agent == data["agent"]
            assert data["group"] is None and data["reserved_mib"] == 768
            self.final_cpu += r.cpu
            del self.live[sid]
        else:
            raise AssertionError(f"unexpected VM transition {kind} at {self.seq}")

    @staticmethod
    def interval(r, data):
        end = data["cpu_end"]
        assert end is not None and end >= r.cpu and data["cpu_us"] == end - r.cpu
        r.cpu = end
        return data["cpu_us"]

    def verify(self, r, data, initial):
        p = data["proof"]
        assert r.agent == data["agent"]
        assert bool(p["baseline_sha256"]) == bool(self.limit)
        assert p["guest_identity"] not in self.identities
        assert p["verification"] not in self.challenges
        if initial:
            assert (
                r.state == "preparing" and p["generation"] == 0 and p["boot_id"] not in self.boots
            )
            self.boots.add(p["boot_id"])
        else:
            assert r.state == "resetting" and p["generation"] == r.proof["generation"] + 1
            assert 0 < p["generation"] <= self.limit
            for key in ("boot_id", "vm_pid", "baseline_sha256"):
                assert p[key] == r.proof[key]
        self.identities.add(p["guest_identity"])
        self.challenges.add(p["verification"])
        r.proof, r.agent, r.state = p, None, "ready"

    def all_ready(self):
        return self.db.execute("SELECT count(*) FROM slots WHERE state='ready'").fetchone()[0] == 3

    def empty(self):
        return self.db.execute("SELECT count(*) FROM slots").fetchone()[0] == 0

    def inventory(self, agents=()):
        """Compare the independent timeline to stable database and client views."""
        self.read()
        expected = {a.id: a.group.id for a in agents}
        rows = list(self.db.execute("SELECT * FROM slots"))
        assert len(rows) == len(self.live) == 3
        assert sum(row["reserved_mib"] for row in rows) == 2304
        assert len({r.proof["vm_pid"] for r in self.live.values()}) == 3
        identities = {}
        for row in rows:
            r = self.live[row["id"]]
            assert row["pooled"] == 1 and row["reusable"] == bool(self.limit)
            assert row["agent"] == r.agent and json.loads(row["proof"]) == r.proof
            assert row["generation"] == r.proof["generation"]
            if agents:
                assert row["state"] == "leased" and r.state == "bound"
                assert row["charged_to"] == expected.pop(r.agent) == r.last_group
                identities[r.agent] = r.proof["guest_identity"]
            else:
                assert row["state"] == r.state == "ready"
                assert row["charged_to"] is None and r.agent is None
        assert not expected
        self.check_totals()
        return identities

    def check_totals(self):
        for gid, cpu, complete in self.db.execute("SELECT id,cpu_us,complete FROM groups"):
            assert complete and cpu == self.charges[gid]
        assert self.events["bind"] - self.events["revoked"] == sum(
            r.state in {"bound", "draining"} for r in self.live.values()
        )

    def finish(self, report, rounds, restarts):
        self.read()
        self.check_totals()
        assert not self.live and report["ledger"] == "ok"
        assert self.events["bind"] == self.events["revoked"] == rounds * 3
        assert self.events["start"] == restarts + 1
        assert self.events["exec"] == rounds * 3 + restarts
        assert self.events["prepared"] == self.events["reserve"] == self.events["destroyed"]
        assert report["created"] == report["destroyed"] == self.events["destroyed"]
        assert report["reserved_mib"] == report["slots"] == 0 and report["pool_paused"]
        assert report["reset_verified"] == self.events["reset_ok"]
        assert self.final_cpu == sum(self.charges.values()) + self.pool_cpu
        assert report["settled_cpu_us"] == {
            "pool": self.pool_cpu,
            "groups": sum(self.charges.values()),
            "unknown_intervals": 0,
        }
        assert self.db.execute("PRAGMA integrity_check").fetchall()[0][0] == "ok"
        assert not self.db.execute("PRAGMA foreign_key_check").fetchall()
        assert (
            self.db.execute("SELECT count(*) FROM groups WHERE state='deleted'").fetchone()[0] == 6
        )
        assert self.db.execute("SELECT count(*) FROM artifacts").fetchone()[0] == 0
