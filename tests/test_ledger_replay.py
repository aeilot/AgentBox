"""Replay normal and incomplete CPU intervals, then change one fact per test."""

import hashlib
import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
from check_ledger import InvalidLedger, replay  # noqa: E402


class LedgerTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.file = Path(directory.name) / "book"
        cfg = dict(capacity=1, slot_mib=768, strategy="snapshot", max_resets=1)
        with closing(sqlite3.connect(self.file)) as db:
            db.executescript((ROOT / "src/bin/agentboxd/schema.sql").read_text())
            db.executemany(
                "INSERT INTO groups(id,name,owner,cpu,memory_mib,cpu_us,created_ms) "
                "VALUES(?,?,?,1,768,7,0)",
                [(name, name, name) for name in ("red", "blue")],
            )
            db.commit()
        self.events = [("start", cfg)]
        for gid in ("red", "blue"):
            self.add("create", group=gid, cpu=1, memory_mib=768)
        self.add("reserve", slot="vm", pooled=True, reusable=True, reserved_mib=768)
        proof = dict(
            generation=0,
            vm_pid=91,
            boot_id="a" * 32,
            baseline_sha256="b" * 64,
            verification="c" * 32,
            guest_identity="d" * 32,
        )
        self.add("prepared", slot="vm", agent=None, proof=proof)
        for generation, gid in enumerate(("red", "blue")):
            start = generation * 10
            claim = dict(agent="job-" + gid, group=gid, slot="vm")
            self.add("pool_cpu", slot="vm", cpu_start=start, cpu_end=start + 3, cpu_us=3)
            self.add(
                "bind",
                **claim,
                reserved_mib=768,
                generation=generation,
                batch="batch",
                cpu_start=start + 3,
            )
            self.add("leased", agents=[{"id": claim["agent"]}], group=gid, batch="batch")
            self.add("exec", agent=claim["agent"], group=gid)
            self.add("draining", **claim)
            self.add("revoked", **claim, cpu_end=start + 10, cpu_us=7)
            if not generation:
                self.add(
                    "reset_ok",
                    slot="vm",
                    agent="job-red",
                    proof=dict(proof, generation=1, verification="e" * 32, guest_identity="f" * 32),
                )
        self.add("retiring", slot="vm", agent="job-blue", group=None, **{"from": "resetting"})
        self.add("pool_cpu", slot="vm", cpu_start=20, cpu_end=22, cpu_us=2)
        self.add("destroyed", slot="vm", agent="job-blue", group=None, reserved_mib=768)
        self.save()

    def add(self, kind, **data):
        self.events.append((kind, data))

    def save(self):
        with closing(sqlite3.connect(self.file)) as db:
            db.execute("DELETE FROM audit")
            db.executemany(
                "INSERT INTO audit(seq,ts_ms,kind,details) VALUES(?,0,?,?)",
                ((i, kind, json.dumps(data)) for i, (kind, data) in enumerate(self.events, 1)),
            )
            db.commit()

    def change(self, sql):
        with closing(sqlite3.connect(self.file)) as db:
            db.execute(sql)
            db.commit()

    def nth(self, kind, index=0):
        return [data for name, data in self.events if name == kind][index]

    def test_resource_policy_must_follow_the_payer(self):
        policy = dict(cpu_weight=350, cpu_burst_us_per_vcpu=10000, memory_low_percent=20)
        entry = ("resource_policy", dict(group="red", version=2, policy=policy))
        self.events.insert(3, entry)
        self.nth("bind")["resource_policy"] = policy
        self.change(
            f"UPDATE groups SET version=2,resource_policy='{json.dumps(policy)}' WHERE id='red'"
        )
        self.save()
        self.assertEqual(replay(self.file)["cross_group_transfers"], 1)
        self.nth("bind", 1)["resource_policy"] = policy
        self.save()
        with self.assertRaisesRegex(InvalidLedger, "wrong binding resource policy"):
            replay(self.file)
        self.nth("bind", 1).pop("resource_policy")
        self.events.insert(9, ("resource_policy", dict(entry[1], version=3)))
        self.save()
        with self.assertRaisesRegex(InvalidLedger, "policy changed while charged"):
            replay(self.file)

    def test_profile_replay_checks_both_host_limits_and_the_group(self):
        profile = dict(policy="test-policy", vcpus=2, guest_memory_mib=512, slot_memory_mib=768)
        settings = self.nth("start")
        settings.update(profiles=[profile], host_vcpus=1, host_memory_mib=1536)
        self.nth("reserve").update(vcpus=2, policy="test-policy")
        for i in range(2):
            self.nth("bind", i).update(vcpus=2)
        self.save()
        with self.assertRaisesRegex(InvalidLedger, "host over budget"):
            replay(self.file)
        settings.update(host_vcpus=2, host_memory_mib=767)
        self.save()
        with self.assertRaisesRegex(InvalidLedger, "host over budget"):
            replay(self.file)
        settings["host_memory_mib"] = 768
        self.save()
        with self.assertRaisesRegex(InvalidLedger, "group over budget"):
            replay(self.file)
        for i in range(2):
            self.nth("create", i).update(cpu=2)
        self.change("UPDATE groups SET cpu=2")
        self.save()
        self.assertEqual(replay(self.file)["cross_group_transfers"], 1)
        profile["vcpus"] = 1
        self.save()
        with self.assertRaisesRegex(InvalidLedger, "profile charge mismatch"):
            replay(self.file)

    def test_valid_history_without_writes(self):
        original = self.file.read_bytes()
        report = replay(self.file)
        self.assertEqual(report["measured_group_cpu_us"], 14)
        self.assertEqual(report["measured_pool_cpu_us"], 8)
        self.assertEqual(report["cross_group_transfers"], 1)
        self.assertEqual(report["verified_resets"], 1)
        self.assertEqual(report["unknown_intervals"], 0)
        self.assertEqual(report["active_reservations"], 0)
        self.assertEqual(self.file.read_bytes(), original)

    def test_volume_block_ownership_and_accounting(self):
        item = dict(group="red", volume="cache", version=0, sealed=False, bytes=0, sha256=None)
        self.add("volume_create", **item)
        digest = hashlib.sha256(b"a").hexdigest()
        item.update(version=1, bytes=1, sha256=digest)
        self.add("volume_publish", **item)
        self.add(
            "volume_fork",
            **dict(item, volume="fork", sealed=True, source="cache", source_version=1),
        )
        self.save()
        with closing(sqlite3.connect(self.file)) as db:
            db.execute("INSERT INTO volume_blocks VALUES(?,?,?)", ("red", digest, b"a"))
            for name in ("cache", "fork"):
                db.execute(
                    "INSERT INTO volumes(id,gid,name,version,sealed,bytes,sha256) VALUES(?,?,?,1,?,1,?)",
                    (name, "red", name, int(name == "fork"), digest),
                )
                db.execute("INSERT INTO volume_chunks VALUES(?,?,0,?)", ("red", name, digest))
            db.commit()
        report = replay(self.file)
        self.assertEqual(report["volume_bytes"], 1)
        self.assertEqual(report["volume_logical_bytes"], 2)
        for sql in (
            "UPDATE volume_blocks SET body=x'62'",
            "UPDATE volume_usage SET bytes=2",
            "UPDATE volume_chunks SET gid='blue' WHERE volume='fork'",
            "UPDATE volumes SET sealed=0 WHERE id='fork'",
            "UPDATE volume_chunks SET offset=131072 WHERE volume='fork'",
        ):
            with self.subTest(sql=sql):
                with closing(sqlite3.connect(self.file)) as db:
                    db.execute(sql)
                    db.commit()
                with self.assertRaises(InvalidLedger):
                    replay(self.file)
                with closing(sqlite3.connect(self.file)) as db:
                    db.execute("UPDATE volume_blocks SET body=x'61'")
                    db.execute("UPDATE volume_usage SET bytes=1")
                    db.execute("UPDATE volume_chunks SET gid='red',offset=0")
                    db.execute("UPDATE volumes SET sealed=1 WHERE id='fork'")
                    db.commit()
        self.nth("volume_fork")["source_version"] = 2
        self.save()
        with self.assertRaisesRegex(InvalidLedger, "invalid volume fork"):
            replay(self.file)

    def test_cross_check_object_total(self):
        with closing(sqlite3.connect(self.file)) as db:
            db.execute("UPDATE artifact_usage SET bytes=1")
            db.commit()
        with self.assertRaisesRegex(InvalidLedger, "artifact total"):
            replay(self.file)

    def test_unknown_is_not_zero(self):
        self.nth("revoked", 1).update(cpu_end=None, cpu_us=None)
        self.nth("pool_cpu", 2).update(cpu_start=None, cpu_us=None)
        self.save()
        with self.assertRaises(InvalidLedger):
            replay(self.file)
        self.change("UPDATE groups SET complete=0,cpu_us=0 WHERE id='blue'")
        result = subprocess.run(
            [sys.executable, ROOT / "tools/check_ledger.py", self.file, "--require-empty"],
            capture_output=True,
            check=False,
        )
        self.assertEqual(result.returncode, 2)
        report = json.loads(result.stdout)
        self.assertEqual(report["unknown_intervals"], 2)
        self.assertEqual(report["measured_group_cpu_us"], 7)
        self.assertNotIn(b"blue", result.stdout + result.stderr)

    def test_wrong_transition_or_charge(self):
        for kind, number, changes in (
            ("reserve", 0, dict(pooled=False)),
            ("reserve", 0, dict(reserved_mib=512)),
            ("bind", 1, dict(generation=0)),
            ("bind", 1, dict(cpu_start=14)),
            ("leased", 1, dict(agents=[])),
            ("exec", 1, dict(group="red")),
            ("pool_cpu", 1, dict(cpu_start=9, cpu_us=4)),
            ("revoked", 1, dict(cpu_us=0)),
            ("draining", 0, dict(agent="job-blue")),
            ("destroyed", 0, dict(group="blue")),
            ("retiring", 0, {"from": "leased"}),
            ("create", 1, dict(memory_mib=512)),
        ):
            with self.subTest(event=kind, change=changes):
                row = self.nth(kind, number)
                original = row.copy()
                row.update(changes)
                self.save()
                with self.assertRaises(InvalidLedger):
                    replay(self.file)
                row.update(original)

    def test_wrong_reset(self):
        proof = self.nth("reset_ok")["proof"]
        for key, value in (
            ("baseline_sha256", "0" * 64),
            ("boot_id", "4" * 32),
            ("generation", 2),
            ("verification", "c" * 32),
            ("guest_identity", "d" * 32),
            ("vm_pid", 99),
        ):
            with self.subTest(field=key):
                old, proof[key] = proof[key], value
                self.save()
                with self.assertRaises(InvalidLedger):
                    replay(self.file)
                proof[key] = old

    def test_missing_interval_even_if_renumbered(self):
        del self.events[-2]
        self.save()
        with self.assertRaises(InvalidLedger):
            replay(self.file)

    def test_unbalanced_account(self):
        self.change("UPDATE groups SET cpu_us=8 WHERE id='red'")
        with self.assertRaises(InvalidLedger):
            replay(self.file)

    def test_discontinuous_sequence(self):
        self.change("DELETE FROM audit WHERE kind='exec'")
        with self.assertRaises(InvalidLedger):
            replay(self.file)


if __name__ == "__main__":
    unittest.main()
