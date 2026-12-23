#!/usr/bin/env python3
"""Replay a complete 0.2 or 1.x ledger in one read transaction. Emit only aggregate results."""

import argparse
import hashlib
import json
import re
import sqlite3
import sys
from collections import Counter
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path


class InvalidLedger(ValueError):
    """A fixed diagnostic that never includes an identity or raw event."""


def require(ok, message):
    if not ok:
        raise InvalidLedger(message)


def natural(number):
    return type(number) is int and number >= 0


DEFAULT_POLICY = dict(cpu_weight=100, cpu_burst_us_per_vcpu=0, memory_low_percent=0)


def resource_policy(value):
    require(
        isinstance(value, dict)
        and value.keys() == DEFAULT_POLICY.keys()
        and all(natural(item) for item in value.values())
        and 1 <= value["cpu_weight"] <= 10000
        and value["cpu_burst_us_per_vcpu"] <= 100000
        and value["memory_low_percent"] <= 100,
        "invalid resource policy",
    )
    return value


def stored_policy(row):
    if "resource_policy" not in row.keys() or row["resource_policy"] is None:
        return DEFAULT_POLICY
    return resource_policy(json.loads(row["resource_policy"]))


@dataclass
class Slot:
    pooled: bool
    reusable: bool
    size: int
    limit: int
    vcpus: int = 1
    policy: str | None = None
    retained: bool = False
    parked: bool = False
    state: str = "preparing"
    proof: dict | None = None
    agent: str | None = None
    group: str | None = None
    batch: str | None = None
    previous: str | None = None
    cpu: int | None = 0
    members: dict = field(default_factory=dict)

    def close_members(self):
        if self.members:
            max(self.members.values(), key=lambda r: r["serial"])["terminal"] = True

    @property
    def generation(self):
        return self.proof["generation"] if self.proof else 0

    def owner(self, event):
        require(self.agent == event["agent"] and self.group == event["group"], "owner mismatch")

    def ready(self, event, initial):
        require(self.state == ("preparing" if initial else "resetting"), "unexpected proof")
        require(self.group is None and self.agent == event["agent"], "unsettled handover")
        proof = event["proof"]
        for key in ("guest_identity", "boot_id", "verification"):
            require(re.fullmatch("[0-9a-f]{32}", proof[key]), "invalid proof identity")
        require(natural(proof["vm_pid"]) and proof["vm_pid"] > 1, "invalid VMM")
        require(natural(proof["generation"]), "invalid generation")
        digest = proof["baseline_sha256"]
        if self.reusable:
            require(re.fullmatch("[0-9a-f]{64}", digest), "invalid baseline")
        else:
            require(digest is None, "one-shot VM has a baseline")
        if initial:
            require(proof["generation"] == 0 and self.proof is None, "wrong initial generation")
        else:
            require(self.reusable and self.proof, "reset on a one-shot VM")
            require(proof["generation"] == self.generation + 1 <= self.limit, "wrong reset count")
            for key in ("vm_pid", "boot_id", "baseline_sha256"):
                require(proof[key] == self.proof[key], "VMM or baseline changed")
            for key in ("guest_identity", "verification"):
                require(proof[key] != self.proof[key], "generation identity did not change")
        self.state, self.proof, self.agent, self.batch = "ready", proof, None, None


class Replay:
    def __init__(self):
        self.seq = 0
        self.config = None
        self.live = {}
        self.reservations = set()
        self.budgets = {}
        self.policies = {}
        self.versions = {}
        self.volumes = {}
        self.volume_ids = set()
        self.workspaces = {}
        self.workspace_digests = {}
        self.members = {}
        self.cpu = Counter()
        self.incomplete = set()
        self.pool_cpu = self.unknown = self.transfers = self.resets = 0
        self.fault = None
        self.follow = None
        self.quarantine = None

    def interval(self, slot, event, group=None):
        end, value = event["cpu_end"], event["cpu_us"]
        require(end is None or natural(end), "invalid CPU counter")
        if slot.cpu is None or end is None:
            require(value is None, "unmeasured CPU charged as known")
            self.unknown += 1
            if group is not None:
                self.incomplete.add(group)
        else:
            require(natural(value) and value == end - slot.cpu, "inconsistent CPU interval")
            if group is None:
                self.pool_cpu += value
            else:
                self.cpu[group] += value
        slot.cpu = end

    def reserve(self, data):
        key, cfg = data["slot"], self.config
        require(cfg and "strategy" in cfg, "requires 0.2 or newer history from first reservation")
        require(key not in self.reservations and len(self.live) < cfg["capacity"], "bad inventory")
        pooled, reusable = data["pooled"], data["reusable"]
        require(type(pooled) is bool and type(reusable) is bool, "invalid pool class")
        require(not pooled or (not self.fault and cfg["strategy"] != "off"), "pool closed")
        require(reusable == (pooled and cfg["strategy"] == "snapshot"), "invalid reuse policy")
        mib = data["reserved_mib"]
        vcpus = data.get("vcpus", 1)
        policy = data.get("policy")
        require(natural(mib) and natural(vcpus) and 1 <= vcpus <= 16, "invalid resources")
        if "profiles" in cfg:
            matches = [m for m in cfg["profiles"] if m["policy"] == policy]
            require(len(matches) == 1, "unknown or ambiguous machine policy")
            machine = matches[0]
            require(
                vcpus == machine["vcpus"]
                and mib == machine["slot_memory_mib"]
                and mib >= machine["guest_memory_mib"] + 128,
                "profile charge mismatch",
            )
            require(
                sum(s.vcpus for s in self.live.values()) + vcpus <= cfg["host_vcpus"]
                and sum(s.size for s in self.live.values()) + mib <= cfg["host_memory_mib"],
                "host over budget",
            )
        else:
            require(vcpus == 1 and mib == cfg["slot_mib"] > 0, "invalid reservation size")
        self.live[key] = Slot(pooled, reusable, mib, cfg["max_resets"], vcpus, policy)
        self.reservations.add(key)

    def budget(self, gid):
        count, memory = self.budgets[gid]
        slots = [s for s in self.live.values() if s.group == gid]
        require(
            sum(s.vcpus for s in slots) <= count and sum(s.size for s in slots) <= memory,
            "group over budget",
        )

    def activate(self, data):
        ids = [entry["id"] for entry in data["agents"]]
        slots = [
            s
            for s in self.live.values()
            if s.state == "binding" and (s.group, s.batch) == (data["group"], data["batch"])
        ]
        require(ids and len(ids) == len(set(ids)) == len(slots), "partial activation")
        require(set(ids) == {s.agent for s in slots}, "wrong batch")
        for s in slots:
            require(not (s.pooled and self.fault), "activation after pool fault")
            if s.previous and s.previous != s.group:
                require(s.reusable and s.generation > 0, "unverified cross-group handover")
                self.transfers += 1
            s.state, s.previous = "leased", s.group

    def membership(self, kind, data):
        lease, group, member = data["agent"], data["group"], data["member"]
        matches = [s for s in self.live.values() if s.agent == lease and s.group == group]
        require(len(matches) == 1, "member without physical lease")
        s = matches[0]
        require(s.state == "leased" and not s.retained and not s.pooled, "invalid shared lease")
        if kind == "member_join":
            require(
                member not in self.members and re.fullmatch("[0-9a-f]{32}", member),
                "invalid member ID",
            )
            require(
                natural(data["lane"]) and data["lane"] < 8 and natural(data["serial"]),
                "invalid lane",
            )
            require(all(r["lane"] != data["lane"] for r in s.members.values()), "duplicate lane")
            row = dict(
                lease=lease,
                gid=group,
                batch=data["batch"],
                lane=data["lane"],
                serial=data["serial"],
                closing=False,
                closed=False,
                terminal=False,
            )
            self.members[member] = s.members[member] = row
            return
        require(member in s.members, "unknown shared member")
        row = s.members[member]
        if kind == "member_fence":
            require(not row["closing"], "duplicate member fence")
            row["closing"] = True
        else:
            require(row["closing"], "member released before fence")
            row["closed"] = True
            del s.members[member]
            require(s.members, "last member released without physical teardown")

    def volume(self, kind, data):
        gid, volume = data["group"], data["volume"]
        number, sealed = data["version"], data["sealed"]
        size, digest = data["bytes"], data["sha256"]
        require(gid in self.budgets, "volume without a Group")
        require(natural(number) and natural(size) and type(sealed) is bool, "invalid volume head")
        if number:
            require(
                0 < size <= 16 << 20 and re.fullmatch("[0-9a-f]{64}", digest),
                "invalid volume publication",
            )
        else:
            require(not size and digest is None and not sealed, "invalid empty volume")
        head = (gid, number, sealed, size, digest)
        if kind in ("volume_create", "volume_fork"):
            require(volume not in self.volume_ids, "reused volume identity")
            self.volume_ids.add(volume)
            if kind == "volume_create":
                require(number == 0, "volume created with data")
            else:
                parent = self.volumes[data["source"]]
                require(
                    number == 1
                    and data["source_version"] > 0
                    and parent[:2] == (gid, data["source_version"])
                    and parent[3:] == head[3:],
                    "invalid volume fork",
                )
        elif kind == "volume_publish":
            require(
                number > 0 and not sealed and self.volumes[volume][:3] == (gid, number - 1, False),
                "invalid volume publication sequence",
            )
        elif kind == "volume_delete":
            require(self.volumes.pop(volume) == head, "volume deletion mismatch")
            return
        else:
            raise InvalidLedger("unknown volume event")
        self.volumes[volume] = head

    def verify_volumes(self, db):
        if db.execute("PRAGMA user_version").fetchone()[0] < 7:
            require(not self.volume_ids, "unexpected volume history")
            return 0
        observed, counts = {}, Counter()
        for volume, gid, number, sealed, size, digest in db.execute(
            "SELECT id,gid,version,sealed,bytes,sha256 FROM volumes"
        ):
            observed[volume] = (gid, number, sealed, size, digest)
            counts[gid] += 1
            require(counts[gid] <= 16, "too many volumes")
            hasher, pos = hashlib.sha256(), 0
            for offset, key, body in db.execute(
                "SELECT offset,c.hash,b.body FROM volume_chunks c JOIN volume_blocks b "
                "ON b.gid=c.gid AND b.hash=c.hash WHERE c.gid=? AND c.volume=? ORDER BY offset",
                (gid, volume),
            ):
                require(
                    offset == pos and len(body) == min(128 << 10, size - pos), "volume chunk order"
                )
                require(hashlib.sha256(body).hexdigest() == key, "volume block digest")
                hasher.update(body)
                pos += len(body)
            require(pos == size and (not size or hasher.hexdigest() == digest), "volume digest")
        require(observed == self.volumes, "volume history mismatch")
        used, orphan = db.execute(
            "SELECT coalesce(sum(length(body)),0),count(*) FILTER (WHERE NOT EXISTS("
            "SELECT 1 FROM volume_chunks c WHERE c.gid=b.gid AND c.hash=b.hash)) FROM volume_blocks b"
        ).fetchone()
        total = db.execute("SELECT bytes FROM volume_usage WHERE singleton=1").fetchone()
        require(not orphan and total and used == total[0], "volume block accounting mismatch")
        return used

    def record(self, seq, kind, data):
        require(seq == self.seq + 1, "missing audit event")
        self.seq = seq
        key = data.get("slot")
        # pool_cpu and terminal revoked are part of two-record transfers.
        if self.follow or kind in ("bind", "destroyed"):
            require(self.follow == (kind, key), "missing CPU handoff")
            self.follow = None
        if self.quarantine and kind != "pool_reset_fault":
            require((kind, key) == ("retiring", self.quarantine), "quarantine not retired")
            self.quarantine = None
        if kind == "start":
            self.config = data
        elif kind in ("create", "resize"):
            gid = data["group"]
            require((gid not in self.cpu) == (kind == "create"), "invalid group creation")
            if kind == "create":
                self.cpu[gid] = 0
                self.policies[gid] = DEFAULT_POLICY
                self.versions[gid] = 1
            else:
                require(gid in self.budgets, "resize after deletion")
                self.versions[gid] += 1
                require(data["version"] == self.versions[gid], "unexpected resize version")
            self.budgets[gid] = data["cpu"], data["memory_mib"]
            self.budget(gid)
        elif kind == "resource_policy":
            gid = data["group"]
            require(gid in self.budgets, "resource policy without Group")
            require(all(s.group != gid for s in self.live.values()), "policy changed while charged")
            self.versions[gid] += 1
            require(data["version"] == self.versions[gid], "unexpected policy version")
            self.policies[gid] = resource_policy(data["policy"])
        elif kind.startswith("volume_"):
            self.volume(kind, data)
        elif kind == "deleted":
            self.volumes = {key: v for key, v in self.volumes.items() if v[0] != data["group"]}
            self.workspaces.pop(data["group"], None)
            self.workspace_digests.pop(data["group"], None)
            del self.budgets[data["group"]]
            require(
                all(s.group != data["group"] for s in self.live.values()), "deleted while charged"
            )
        elif kind == "pool_reset_fault":
            require(
                self.quarantine
                and self.live[self.quarantine].state == "resetting"
                and data["quarantine_seq"] == seq - 1,
                "orphan reset fault",
            )
            self.fault = seq
            self.follow = ("retiring", self.quarantine)
        elif kind == "pool_resume_fence":
            require(not any(s.pooled for s in self.live.values()), "resumed with global inventory")
            require(data.get("reset_fault_seq") == self.fault, "unacknowledged reset fault")
            self.fault = None
        elif kind == "reserve":
            self.reserve(data)
        elif kind == "leased":
            self.activate(data)
        elif kind in {"member_join", "member_fence", "member_left"}:
            self.membership(kind, data)
        elif kind in {"session_open", "session_resume", "session_park"}:
            matches = [
                s
                for s in self.live.values()
                if s.state == "leased" and s.agent == data["agent"] and s.group == data["group"]
            ]
            require(
                len(matches) == 1 and not matches[0].pooled and not matches[0].members,
                "retention requires an exclusive private lease",
            )
            session = matches[0]
            if kind == "session_open":
                require(not session.retained and 1 <= data["idle_s"] <= 3600, "invalid retention")
                session.retained = True
            elif kind == "session_park":
                require(session.retained and not session.parked, "invalid park")
                session.parked = True
            else:
                require(session.parked, "resume without park")
                session.parked = False
        elif kind in {"exec", "workspace", "connect_port", "workspace_import", "workspace_clone"}:
            if kind in {"workspace", "workspace_import", "workspace_clone"}:
                gid = data["group"]
                version = self.workspaces.get(gid, (0, 0))[0] + 1
                require(gid in self.budgets and version == data["version"], "workspace sequence")
                require(0 <= data["bytes"] <= 16 << 20, "invalid workspace size")
                digest = data.get("sha256")
                if digest is not None:
                    require(
                        re.fullmatch("[0-9a-f]{64}", digest) and data["bytes"],
                        "invalid workspace digest",
                    )
                if kind == "workspace_clone":
                    source = data["source"]
                    require(
                        source != gid
                        and version == 1
                        and self.workspaces.get(source) == (data["source_version"], data["bytes"])
                        and self.workspace_digests.get(source, digest) == digest,
                        "invalid clone source",
                    )
                if digest is None:
                    self.workspace_digests.pop(gid, None)
                else:
                    self.workspace_digests[gid] = digest
                self.workspaces[gid] = version, data["bytes"]
                if kind != "workspace":
                    require(digest and data.get("agent") is None, "invalid offline publication")
                    return
                if data["agent"] is None:
                    require(data["bytes"] == 0, "workspace write without a lease")
                    return
            require(
                any(
                    s.state == "leased"
                    and not s.parked
                    and s.agent == data["agent"]
                    and s.group == data["group"]
                    and (
                        (not s.members and "member" not in data)
                        or (
                            kind == "exec"
                            and data.get("member") in s.members
                            and not s.members[data["member"]]["closing"]
                        )
                    )
                    for s in self.live.values()
                ),
                "execution outside lease",
            )
        elif key is not None:
            self.instance(key, kind, data)
        else:
            require(
                kind
                in {"batch_aborted", "interrupted_admissions", "deleting", "replenish", "prewarm"},
                "unknown audit event",
            )

    def instance(self, key, kind, data):
        s = self.live[key]
        if kind in ("prepared", "reset_ok"):
            s.ready(data, kind == "prepared")
            self.resets += kind == "reset_ok"
        elif kind == "pool_cpu":
            require(s.state in ("ready", "retiring") and s.group is None, "wrong pool payer")
            require(data["cpu_start"] == s.cpu, "pool CPU discontinuity")
            self.interval(s, data)
            self.follow = ("bind" if s.state == "ready" else "destroyed", key)
        elif kind == "bind":
            require(s.state == "ready" and data["generation"] == s.generation, "stale binding")
            require(not (s.pooled and self.fault), "binding after pool fault")
            require(s.size == data["reserved_mib"] and data["cpu_start"] == s.cpu, "bad charge")
            require(s.vcpus == data.get("vcpus", 1), "bad CPU charge")
            require(
                resource_policy(data.get("resource_policy", DEFAULT_POLICY))
                == self.policies[data["group"]],
                "wrong binding resource policy",
            )
            if "profiles" in self.config:
                require(
                    any(m["policy"] == s.policy for m in self.config["profiles"]), "stale profile"
                )
            s.state, s.agent, s.group, s.batch = (
                "binding",
                data["agent"],
                data["group"],
                data["batch"],
            )
            self.budget(s.group)
        elif kind == "draining":
            s.owner(data)
            require(s.state in ("binding", "leased"), "invalid drain")
            s.state = "draining"
            s.close_members()
        elif kind == "revoked":
            s.owner(data)
            require(s.state in ("draining", "retiring") and s.group, "invalid revocation")
            self.interval(s, data, s.group)
            if s.state == "retiring":
                self.follow = ("destroyed", key)
            else:
                s.state, s.group = "resetting", None
        elif kind == "quarantine":
            require(data["generation"] == s.generation, "stale quarantine")
            self.quarantine = key
        elif kind == "host_restart":
            require(data["pooled"] == s.pooled and data["generation"] == s.generation, "wrong boot")
        elif kind == "retiring":
            s.owner(data)
            require(s.state != "retiring" and data["from"] == s.state, "invalid retirement")
            s.state = "retiring"
            s.close_members()
        elif kind == "destroyed":
            s.owner(data)
            require(s.state == "retiring" and s.size == data["reserved_mib"], "invalid teardown")
            for row in s.members.values():
                row["closed"] = True
            del self.live[key]
        else:
            raise InvalidLedger("unknown slot event")

    def finish(self, db):
        require(self.config and self.follow is None and self.quarantine is None, "unfinished audit")
        groups = 0
        for row in db.execute("SELECT * FROM groups"):
            group = row["id"]
            groups += 1
            require(group in self.cpu and row["cpu_us"] == self.cpu[group], "group CPU mismatch")
            require(row["version"] == self.versions[group], "group version mismatch")
            require(stored_policy(row) == self.policies[group], "group resource policy mismatch")
            require(
                row["complete"] == (group not in self.incomplete), "group completeness mismatch"
            )
            expected = None if row["state"] == "deleted" else (row["cpu"], row["memory_mib"])
            require(self.budgets.get(group) == expected, "group budget mismatch")
        require(len(self.cpu) == groups, "missing group")
        slots = 0
        for row in db.execute("SELECT * FROM slots"):
            s = self.live[row["id"]]
            expected_policy = self.policies[s.group] if s.group else DEFAULT_POLICY
            require(stored_policy(row) == expected_policy, "slot resource policy mismatch")
            slots += 1
            proof = json.loads(row["proof"]) if row["proof"] else None
            require(
                s.state == row["state"]
                and s.proof == proof
                and s.generation == row["generation"]
                and s.pooled == row["pooled"]
                and s.reusable == row["reusable"],
                "inventory mismatch",
            )
            require(
                s.agent == row["agent"]
                and s.group == row["charged_to"]
                and s.vcpus == (row["vcpus"] if "vcpus" in row.keys() else 1)
                and (s.policy is None or s.policy == row["policy"])
                and s.size == row["reserved_mib"],
                "current charge mismatch",
            )
            require(
                s.cpu == row["cpu_start" if s.group else "pool_start"], "open CPU interval mismatch"
            )
        require(len(self.live) == slots, "missing reservation")
        retained = {
            s.agent: (s.group, s.parked)
            for s in self.live.values()
            if s.state == "leased" and s.retained
        }
        actual = {}
        if db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='retained'"
        ).fetchone():
            actual = {
                r["agent"]: (r["gid"], r["parked_ms"] is not None)
                for r in db.execute("SELECT * FROM retained")
            }
        require(actual == retained, "retained inventory mismatch")
        if db.execute("PRAGMA user_version").fetchone()[0] >= 5:
            n = 0
            for row in db.execute(
                "SELECT id,gid,lease,batch,lane,serial,closing_ms IS NOT NULL AS closing,"
                "closed_ms IS NOT NULL AS closed,terminal FROM shared_members"
            ):
                entry = dict(row)
                member = entry.pop("id")
                require(self.members.get(member) == entry, "shared membership mismatch")
                n += 1
            require(n == len(self.members), "missing shared member")
        staged = 0
        if db.execute("PRAGMA user_version").fetchone()[0] >= 4:
            observed = {}
            for gid, version, agent in db.execute("SELECT gid,version,agent FROM workspaces"):
                require(gid in self.budgets, "workspace owner mismatch")
                if agent is not None:
                    require(
                        any(
                            s.agent == agent and s.group == gid and s.state == "leased"
                            for s in self.live.values()
                        ),
                        "stale workspace writer",
                    )
                current = 0
                for image, pending, size, received, digest in db.execute(
                    "SELECT id,staged,bytes,received,sha256 FROM workspace_images WHERE gid=?",
                    (gid,),
                ):
                    actual, hasher = 0, hashlib.sha256()
                    for offset, block in db.execute(
                        "SELECT offset,body FROM workspace_chunks WHERE image=? ORDER BY offset",
                        (image,),
                    ):
                        require(offset == actual, "workspace chunk order")
                        actual += len(block)
                        hasher.update(block)
                    require(actual == received, "workspace byte count")
                    if pending:
                        require(agent is not None, "orphan workspace upload")
                        staged += size
                    else:
                        require(actual == size and hasher.hexdigest() == digest, "workspace digest")
                        require(
                            self.workspace_digests.get(gid, digest) == digest,
                            "history digest mismatch",
                        )
                        current = size
                if version or current:
                    observed[gid] = version, current
            require(observed == self.workspaces, "workspace history mismatch")
            require(db.execute("PRAGMA foreign_key_check").fetchone() is None, "orphan reference")
        return {
            "volume_bytes": self.verify_volumes(db),
            "volume_logical_bytes": sum(v[3] for v in self.volumes.values()),
            "workspace_bytes": sum(size for _, size in self.workspaces.values()),
            "workspace_staged_bytes": staged,
            "events": self.seq,
            "reservations": len(self.reservations),
            "active_reservations": slots,
            "groups_vcpus": sum(s.vcpus for s in self.live.values() if s.group is not None),
            "pool_vcpus": sum(s.vcpus for s in self.live.values() if s.group is None),
            "groups_mib": sum(s.size for s in self.live.values() if s.group is not None),
            "pool_mib": sum(s.size for s in self.live.values() if s.group is None),
            "verified_resets": self.resets,
            "cross_group_transfers": self.transfers,
            "reset_blocked": self.fault is not None,
            "measured_group_cpu_us": sum(self.cpu.values()),
            "measured_pool_cpu_us": self.pool_cpu,
            "unknown_intervals": self.unknown,
        }


def replay(path):
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.executescript("PRAGMA trusted_schema=OFF; PRAGMA query_only=ON; BEGIN;")
        version = db.execute("PRAGMA user_version").fetchone()[0]
        require(version in (2, 3, 4, 5, 6, 7), "requires ledger version 2 through 7")
        if version >= 3:
            total = db.execute("SELECT bytes FROM artifact_usage WHERE singleton=1").fetchone()
            used = db.execute("SELECT coalesce(sum(length(body)),0) FROM artifacts").fetchone()[0]
            require(total and total[0] == used, "artifact total disagrees with live objects")
        history = Replay()
        try:
            for seq, kind, raw in db.execute("SELECT seq,kind,details FROM audit ORDER BY seq"):
                history.record(seq, kind, json.loads(raw))
            return history.finish(db)
        except InvalidLedger as exc:
            raise InvalidLedger(f"at event {history.seq}: {exc}") from None
        except (TypeError, ValueError, KeyError, IndexError, AttributeError, RecursionError):
            raise InvalidLedger(f"malformed or incomplete history at event {history.seq}") from None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("ledger", type=Path)
    parser.add_argument("--require-empty", action="store_true", help="require complete teardown")
    args = parser.parse_args()
    try:
        result = replay(args.ledger)
    except InvalidLedger as exc:
        print(exc, file=sys.stderr)
        return 1
    except (sqlite3.Error, OSError):
        print("cannot read ledger or schema", file=sys.stderr)
        return 1
    print(json.dumps(result, sort_keys=True))
    if args.require_empty and result["active_reservations"]:
        print("reservations still present", file=sys.stderr)
        return 1
    if result["unknown_intervals"]:
        print("CPU measurement incomplete", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
