"""Reject incomplete JSONL records even if their final summary declares success.

Both short samples are actual Linux KVM output from the same job, without the
GitHub timestamp prefix. https://github.com/aeilot/AgentBox/actions/runs/51220992531/job/158210718339
"""

import json
import sys
import unittest
from copy import deepcopy
from dataclasses import replace
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "tools"))
from check_endurance import PLANS, verify, verify_counts, verify_file  # noqa: E402


def sample(strategy):
    with (HERE / "fixtures" / f"ci45-{strategy}.jsonl").open() as rows:
        return [json.loads(line) for line in rows]


class EnduranceReportTests(unittest.TestCase):
    def setUp(self):
        self.events = sample("snapshot")
        self.plan = PLANS["ci45"]

    def test_real_smoke_summaries(self):
        for strategy in ("replace", "snapshot"):
            with self.subTest(strategy=strategy):
                records = sample(strategy)
                self.assertEqual(verify(records, self.plan, strategy), records[-1])
                with self.assertRaises(ValueError):
                    verify(records, PLANS["linux4h"], strategy)

    def test_short_plans_bind_the_expected_machine(self):
        self.assertEqual(replace(self.plan, arch="aarch64"), PLANS["arm45"])
        records = HERE.parent / "docs/evidence/1.1-3d6b8d4"
        for correct, other in (("ci45", "arm45"), ("arm45", "ci45")):
            for mode in ("replace", "snapshot"):
                file = records / f"{PLANS[correct].arch}-{mode}.jsonl"
                with self.subTest(arch=correct, mode=mode):
                    verify_file(file, PLANS[correct], mode)
                    with self.assertRaisesRegex(ValueError, "unexpected environment"):
                        verify_file(file, PLANS[other], mode)

    def test_incomplete_out_of_order_and_concatenated(self):
        events = self.events
        for records in (
            events[:-1],
            events[1:],
            events[:1] + events[-1:],
            events[:2] + events[3:],
            events[:3] + events[2:],
            events + events,
            events[:-1] + sample("replace")[-1:],
        ):
            with self.assertRaises(ValueError):
                verify(records, self.plan, "snapshot")

    def test_ledger_coverage_timing_and_resources(self):
        for index, path, value in (
            (0, "environment.dev", True),
            (1, "transfers", 1),
            (1, "transfers", False),
            (2, "elapsed_s", 3.2),
            (2, "restarts", 10),
            (3, "elapsed_s", 200),
            (-1, "max_resets", 1),
            (-1, "same_vm_cross_group_transfers", 39),
            (-1, "daemon_restarts", 0),
            (-1, "stale_denials", 0),
            (-1, "unique_random_samples", 0),
            (-1, "elapsed_s", 44.99),
            (-1, "final.pool_mib", 768),
            (-1, "final.slots", False),
            (-1, "final.settled_cpu_us.unknown_intervals", False),
            (-1, "final.settled_cpu_us.unknown_intervals", 1),
            (-1, "final.destroyed", 1),
            (-1, "final.pool_paused", False),
            (-1, "latency_ms.batch.p50", float("nan")),
            (-1, "ready_resources.peak.daemon_fds", 256),
            (-1, "ready_resources.peak.ledger_kib", 1),
        ):
            with self.subTest(path=path):
                events = deepcopy(self.events)
                obj = events[index]
                *keys, last = path.split(".")
                for key in keys:
                    obj = obj[key]
                obj[last] = value
                with self.assertRaises(ValueError):
                    verify(events, self.plan, "snapshot")

    def test_pacing_and_single_policy_plans(self):
        with self.assertRaisesRegex(ValueError, "wrong policy"):
            verify(sample("replace"), replace(self.plan, policy="snapshot"), "replace")
        events = self.events
        events[-1]["period_ms"] = 15000
        with self.assertRaisesRegex(ValueError, "invalid pacing"):
            verify(events, replace(self.plan, period_ms=15000), "snapshot")

    def test_independent_first_restores(self):
        checkpoint = dict(
            strategy="snapshot",
            rounds=1200,
            restarts=4,
            transfers=1800,
            resets=1800,
            destroyed=1800,
        )
        plan = PLANS["linux4h-rotation"]
        verify_counts(checkpoint, plan, "snapshot")
        # After an odd number of rounds, the final three restores have
        # not yet been followed by a cross-group handover.
        checkpoint.update(rounds=1201, resets=1803)
        verify_counts(checkpoint, plan, "snapshot")
        with self.assertRaises(ValueError):
            verify_counts(checkpoint, PLANS["linux4h"], "snapshot")
        checkpoint.update(transfers=1803)
        with self.assertRaises(ValueError):
            verify_counts(checkpoint, plan, "snapshot")

    def test_no_hypervisor_fallback(self):
        for field, value in (
            ("dev", True),
            ("landlock_scoped", False),
            ("accel", "tcg"),
            ("kernel", ""),
            ("qemu", ""),
            ("qemu", None),
        ):
            events = deepcopy(self.events)
            for i in (0, -1):
                events[i]["environment"][field] = value
            with self.assertRaises(ValueError):
                verify(events, self.plan, "snapshot")
