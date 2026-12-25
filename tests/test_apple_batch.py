"""Negative tests for the continuous-clock batch evidence."""

import copy
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
from report_apple_batch import WIDTHS, summarize  # noqa: E402
from test_apple_cold import NAMES, PIN, RESOURCES, fixture  # noqa: E402

PROBE = fixture()["warmups"][0]["VZ"]["probe"]


def batch(strategy, width, step, shift):
    """One batch whose lease boundaries fall on multiples of `step` ms."""
    leases, ready = [], []
    for i in range(width):
        at = 10 * step * i + 1 + shift
        leases.append(
            dict(
                requested=at,
                spawned=at + 6 * step,
                result=at + 7 * step,
                stop=at + 7 * step + 1,
                reclaimed=at + 8 * step,
                probe=PROBE,
            )
        )
        ready.append(int(at + 5 * step) if i == 0 else int(at - step))
    end = leases[-1]["reclaimed"]
    pool, snapshot = strategy == "pool", strategy == "snapshot"
    return dict(
        leases=leases,
        end_ms=end + 3 * step if pool else end,
        ready_ms=ready if pool else None,
        ledger=dict(
            reserved=1 if snapshot else width + pool,
            prepared=1 if snapshot else width + pool,
            bound=width,
            resets=width - 1 if snapshot else 0,
            destroyed=1 if snapshot else width + pool,
            quarantined=0,
            bound_slots=1 if snapshot else width,
            generations=list(range(width)) if snapshot else [0] * width,
            groups=min(width, 2),
        ),
    )


def run(strategy="none"):
    env = fixture()["environment"]
    for key in ("baseline_first", "trace"):
        del env[key]
    names = NAMES if strategy != "snapshot" else NAMES[:1]
    env["strategy"] = strategy
    env["mode"] = dict(none="none", pool="fresh", snapshot="global")[strategy]
    env["resources"] = dict(RESOURCES, reuse=env["mode"])
    env["host_slots"] = 2 if strategy == "pool" else 1
    env["profiles"] = {k: env["profiles"][k] for k in names}
    env["policies"] = {str(w): dict.fromkeys(names, PIN) for w in WIDTHS}

    def turn(width, first, shift=0):
        return dict(
            width=width,
            first=first,
            **{k: batch(strategy, width, 10 if k == "VZ" else 12, shift) for k in names},
        )

    return dict(
        schema=1,
        environment=env,
        warmups=[turn(2, names[0])],
        samples=[turn(w, names[-i], i / 2) for w in WIDTHS for i in (0, 1)],
        final={k: dict(slots=0, reserved_mib=0, unknown_intervals=9) for k in names},
    )


class BatchEvidence(unittest.TestCase):
    def test_new_vms_report_the_continuous_clock_and_handoff(self):
        out = summarize([run()])
        self.assertEqual(out["strategy"], "none")
        row = out["batches"]["2"]
        # Ends 100 + 1 + 80 against 120 + 1 + 96.
        self.assertEqual(row["wall_ms"]["VZ"], [181, 181.5])
        self.assertEqual(row["vz_minus_baseline_ms"], [-36, -36])
        self.assertEqual(row["ledger"]["VZ"], dict(vms=2, destroyed=2, resets=0, unused=0))
        # A's stop at 72, B's result at 171.
        self.assertEqual(out["handoff_ms"]["VZ"], dict(count=22, median=99))

    def test_pool_counts_stock_hits_misses_and_spares(self):
        out = summarize([run("pool")])
        row = out["batches"]["4"]
        self.assertEqual(row["ledger"]["VZ"], dict(vms=5, destroyed=5, resets=0, unused=1))
        self.assertEqual(row["hits"]["VZ"], [3, 3])
        self.assertEqual(row["initial_stock_ms"]["VZ"], [61, 61.5])
        self.assertEqual(row["drain_ms"]["VZ"], [30, 30])
        self.assertEqual(row["miss_wait_ms"]["VZ"], [0, 0])

    def test_snapshot_reuses_one_vm_and_has_no_baseline(self):
        out = summarize([run("snapshot")])
        row = out["batches"]["8"]
        self.assertEqual(row["ledger"]["VZ"], dict(vms=1, destroyed=1, resets=7, unused=0))
        self.assertNotIn("vz_minus_baseline_ms", row)
        bad = run("snapshot")
        bad["environment"]["profiles"] = fixture()["environment"]["profiles"]
        with self.assertRaises(ValueError):
            summarize([bad])

    def test_reject_unreconciled_ledgers_clocks_and_order(self):
        for strategy in ("none", "pool", "snapshot"):
            sample = run(strategy)
            first = sample["samples"][0]
            ledger, leases = first["VZ"]["ledger"], first["VZ"]["leases"]
            cases = [
                (ledger, {"destroyed": ledger["destroyed"] - 1}),
                (ledger, {"reserved": ledger["reserved"] + 1}),
                (ledger, {"prepared": 0}),
                (ledger, {"bound": 3}),
                (ledger, {"resets": 5}),
                (ledger, {"quarantined": 1}),
                (ledger, {"groups": 1}),
                (ledger, {"generations": [1, 0]}),
                (ledger, {"bound_slots": 3}),
                (ledger, {"destroyed": True}),
                (leases[0], {"spawned": 0.5}),
                (leases[1], {"requested": 1}),
                (leases[1], {"probe": "other"}),
                (leases[1], {"stop": float("nan")}),
                (first["VZ"], {"end_ms": leases[-1]["reclaimed"] - 1}),
                (first["VZ"], {"leases": leases[:1]}),
                (first, {"width": 4}),
                (first, {"first": "BoxLite"}),
                (sample["final"]["VZ"], {"slots": 1}),
                (sample["final"]["VZ"], {"reserved_mib": 768}),
                (sample["environment"], {"mode": "cycle"}),
                (sample["environment"]["resources"], {"network": "shared"}),
                (sample["environment"], {"strategy": "other"}),
                (sample["environment"]["policies"], {"2": {}}),
                (sample["environment"], {"host_slots": 3}),
            ]
            for obj, bad in cases:
                with (
                    self.subTest(strategy=strategy, bad=bad),
                    patch.dict(obj, bad),
                    self.assertRaises(ValueError),
                ):
                    summarize([sample])

    def test_require_each_width_in_both_orders_and_no_repeats(self):
        sample = run()
        for change in (
            lambda s: s["samples"].pop(),
            lambda s: s["samples"][1].update(first="VZ"),
            lambda s: s["warmups"].clear(),
        ):
            bad = copy.deepcopy(sample)
            change(bad)
            with self.assertRaises(ValueError):
                summarize([bad])
        with self.assertRaisesRegex(ValueError, "duplicate"):
            summarize([sample, copy.deepcopy(sample)])
        with self.assertRaisesRegex(ValueError, "incompatible"):
            summarize([sample, run("pool")])

    def test_daemon_control_holds_guest_and_worker_fixed(self):
        other = "VZDaemonControl"
        sample = run("pool")
        env = sample["environment"]
        env["comparison"] = "daemon"
        vz = env["profiles"]["VZ"]
        vz["agentbox_binary"] = PIN
        control = dict(vz, agentbox_binary="b" * 64, agentbox_policy="c" * 64)
        env["profiles"] = {"VZ": vz, other: control}
        env["policies"] = {w: {"VZ": PIN, other: "c" * 64} for w in env["policies"]}
        sample["final"][other] = sample["final"].pop("GuardedHVF")
        for turn in sample["warmups"] + sample["samples"]:
            turn[other] = turn.pop("GuardedHVF")
            if turn["first"] == "GuardedHVF":
                turn["first"] = other
        out = summarize([sample])
        self.assertEqual(out["comparison"], "daemon")
        self.assertEqual(out["batches"]["2"]["vz_wins"], 2)
        for obj, bad in [
            (control, {"agentbox_binary": PIN}),
            (control, {"apple_worker": "d" * 64}),
            (env, {"agentbox_binary": "d" * 64}),
            (env, {"comparison": "guardedhvf"}),
            (env, {"comparison": "kernel"}),
        ]:
            with self.subTest(bad=bad), patch.dict(obj, bad), self.assertRaises(ValueError):
                summarize([sample])
        with self.assertRaises(ValueError):
            summarize([sample, run("pool")])

    def test_managed_guarded_hvf_never_restores(self):
        bad = run()
        bad["samples"][0]["GuardedHVF"]["ledger"].update(
            resets=1, destroyed=1, reserved=1, prepared=1, bound_slots=1
        )
        with self.assertRaises(ValueError):
            summarize([bad])


if __name__ == "__main__":
    unittest.main()
