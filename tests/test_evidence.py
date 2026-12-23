"""A corrupted trace must fail the endurance verifier even if final totals look plausible."""

import tempfile
import unittest
from pathlib import Path

from evidence import History


class HandoverChecks(unittest.TestCase):
    def setUp(self):
        # Only the typed transition checker is exercised here. Real KVM
        # acceptance reads a separate, unmodified daemon-owned database.
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "events.sqlite"
        path.touch()
        self.history = self.enterContext(History(path, 1))
        self.record("reserve", pooled=True, reusable=True, reserved_mib=768)
        self.proof = dict(
            boot_id="boot",
            vm_pid=12,
            baseline_sha256="digest",
            guest_identity="original",
            verification="initial",
            generation=0,
        )
        self.record("prepared", agent=None, proof=self.proof)
        self.record("pool_cpu", cpu_start=0, cpu_end=10, cpu_us=10)
        self.record("bind", generation=0, reserved_mib=768, cpu_start=10, group="a", agent="x")
        self.record("draining", group="a", agent="x")

    def record(self, kind, **data):
        self.history.record(kind, dict(data, slot="s"))

    def test_missing_or_discontinuous_cpu_readings(self):
        for cpu, delta in [(9, -1), (21, 10), (None, 0), (20, None)]:
            with self.subTest(cpu=cpu, delta=delta), self.assertRaises(AssertionError):
                self.record("revoked", group="a", agent="x", cpu_end=cpu, cpu_us=delta)

    def test_changed_physical_identity_and_replayed_evidence(self):
        self.record("revoked", group="a", agent="x", cpu_end=20, cpu_us=10)
        reset = dict(self.proof, guest_identity="next", verification="new", generation=1)
        for key in (
            "vm_pid",
            "boot_id",
            "baseline_sha256",
            "guest_identity",
            "verification",
            "generation",
        ):
            value = (
                self.proof[key]
                if key in {"generation", "guest_identity", "verification"}
                else "other"
            )
            with self.subTest(change=key), self.assertRaises(AssertionError):
                self.record("reset_ok", agent="x", proof=reset | {key: value})
        self.record("reset_ok", agent="x", proof=reset)
        self.assertEqual(self.history.transfers, 0)
        with self.assertRaises(AssertionError):
            self.record("pool_cpu", cpu_start=19, cpu_end=23, cpu_us=4)
        self.record("pool_cpu", cpu_start=20, cpu_end=23, cpu_us=3)
        with self.assertRaises(AssertionError):
            self.record("bind", generation=1, reserved_mib=768, cpu_start=23, group="a", agent="y")
        self.record("bind", generation=1, reserved_mib=768, cpu_start=23, group="b", agent="y")
        self.assertEqual(self.history.transfers, 1)

    def test_alternative_payer_or_skipped_reset(self):
        with self.assertRaises(AssertionError):
            self.record("revoked", group="b", agent="x", cpu_end=20, cpu_us=10)
        self.record("revoked", group="a", agent="x", cpu_end=20, cpu_us=10)
        with self.assertRaises(AssertionError):
            self.record("retiring", **{"from": "resetting"})
