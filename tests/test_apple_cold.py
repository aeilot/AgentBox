"""Negative and clock-boundary tests for the paired cold-start evidence."""

import copy
import sys
import unittest
from hashlib import sha256
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
from report_apple_bench import COLD_PROOF, PAYLOAD_HASH  # noqa: E402
from report_apple_cold import NAMES, RESOURCES, load, summarize  # noqa: E402

PIN = "a" * 64


def profile(native):
    image = "sha256:" + sha256(f"{PIN}:{PIN}".encode()).hexdigest()
    guest = "sha256:" + sha256(f"apple-squashfs-v1:{image}:{PIN}".encode()).hexdigest()
    backend = dict(
        protocol=1,
        version="0.1.0",
        confinement="seatbelt-v1",
        probes_passed=True,
        libraries=28,
        qemu_sha256=PIN,
        runtime_sha256=PIN,
        policy_sha256=PIN,
    )
    return dict(
        guest=guest,
        agentbox_accel="apple" if native else "hvf-guarded",
        apple_boot_seed=native,
        hvf_managed=not native,
        dev=native,
        cgroups=False,
        apple_worker=PIN if native else None,
        hvf_backend=None if native else backend,
        hvf_backend_sha256=None if native else PIN,
        hvf_policy_sha256=None if native else PIN,
        qemu_sha256=None if native else PIN,
        agentbox_policy=PIN,
        kernel=PIN,
        initrd=PIN,
        runtime_layer=PIN,
    )


def fixture(trace=False):
    env = dict(
        host="macOS-arm64",
        host_cpus=10,
        cpu="Apple M4",
        host_build="26B131",
        host_memory=1,
        arch="arm64",
        harness=PIN,
        measurement_helper=PIN,
        agentbox_base_commit="0" * 40,
        agentbox_binary=PIN,
        command=PIN,
        profiles={k: profile(k == "VZ") for k in NAMES},
        mode="none",
        reservation_mib=768,
        resources=RESOURCES.copy(),
        baseline_first=False,
        trace=trace,
    )
    history = dict(
        distinct_slots=3,
        generations=[0] * 3,
        group_changes=2,
        reservations=3,
        resets=0,
        final_slots=0,
        final_reserved_mib=0,
        cpu_unknown_intervals=9,
    )
    audit = {k: copy.deepcopy(history) for k in NAMES}
    pairs = []
    for i in range(3):
        pair = {"first": NAMES[(1 + i) % 2]}
        for name in NAMES:
            native = name == "VZ"
            pair[name] = dict(
                spawn_ms=(900, 120, 135)[i] if native else 130,
                execute_ms=8,
                reclaim_ms=6,
                probe=f"3.12.16 {PIN} 65534 {PAYLOAD_HASH}",
            )
            if trace:
                stages = dict.fromkeys(COLD_PROOF, 10)
                stages.update(BootVerify=100, Launch=1000, Ready=108000)
                if native:
                    stages.update(
                        ImageVerify=5000,
                        FrameworkConfigure=6000,
                        FrameworkDisk=5000,
                        FrameworkStart=(99000, 75000, 79000)[i],
                        FrameworkDispatch=200,
                        FrameworkSubmit=750,
                        FrameworkContinuation=50,
                    )
                else:
                    stages.update(
                        ConnectGuest=1000,
                        ConnectQmp=100,
                        Greeting=200,
                        Capabilities=100,
                        Resume=100,
                    )
                pair[name]["stages_us"] = stages
        pairs.append(pair)
    return dict(schema=1, environment=env, audit=audit, warmups=pairs[:1], samples=pairs[1:])


class ColdEvidence(unittest.TestCase):
    def test_pair_then_aggregate_and_drop_whole_warmup(self):
        first = fixture()
        second = copy.deepcopy(first)
        second["environment"]["baseline_first"] = True
        for pair in second["warmups"] + second["samples"]:
            pair["first"] = next(k for k in NAMES if k != pair["first"])
        # The median of paired deltas differs from the difference of medians.
        second["samples"][0]["GuardedHVF"]["spawn_ms"] = 100
        second["samples"][1]["GuardedHVF"]["spawn_ms"] = 156
        second["samples"][1]["VZ"]["spawn_ms"] = 130
        out = summarize([first, second])
        self.assertEqual(out["pairs"], 4)
        self.assertEqual(
            out["median_ms"]["spawn"],
            dict(VZ=125, GuardedHVF=130, paired_vz_minus_baseline=-2.5, vz_wins=2),
        )
        self.assertEqual(out["median_ms"]["lifecycle"]["VZ"], 139)

    def test_trace_is_nested_and_additive(self):
        result = summarize([fixture(True)])
        self.assertEqual(result["mean_vz_start_ms"]["VZ"], 77)
        parts = result["mean_spawn_parts_ms"]["VZ"]
        self.assertEqual(parts["callback_wait"], 76)
        self.assertEqual(parts["configure_other"], 1)
        self.assertAlmostEqual(sum(parts.values()), 127.5)
        self.assertAlmostEqual(sum(result["mean_spawn_parts_ms"]["GuardedHVF"].values()), 130)

    def test_control_changes_only_the_kernel(self):
        run = fixture(True)
        profiles = run["environment"]["profiles"]
        control = profiles["VZControl"] = profiles["VZ"].copy()
        del profiles["GuardedHVF"]
        run["audit"]["VZControl"] = run["audit"].pop("GuardedHVF")
        for pair in run["warmups"] + run["samples"]:
            if pair["first"] == "GuardedHVF":
                pair["first"] = "VZControl"
            del pair["GuardedHVF"]
            pair["VZControl"] = copy.deepcopy(pair["VZ"])
        with self.assertRaisesRegex(ValueError, "kernel control"):
            summarize([run])
        control["kernel"] = "c" * 64
        image = "sha256:" + sha256(f"{control['kernel']}:{PIN}".encode()).hexdigest()
        control["guest"] = (
            "sha256:" + sha256(f"apple-squashfs-v1:{image}:{PIN}".encode()).hexdigest()
        )
        self.assertEqual(summarize([run])["mean_vz_start_ms"]["VZControl"], 77)
        for k in ("initrd", "apple_worker", "runtime_layer"):
            with (
                patch.dict(control, {k: "d" * 64}),
                self.assertRaisesRegex(ValueError, "kernel control"),
            ):
                summarize([run])

    def test_refuse_incomparable_samples(self):
        run = fixture(True)
        env = run["environment"]
        hvf = env["profiles"]["GuardedHVF"]
        first = run["samples"][0]
        for obj, bad in [
            (env["resources"], {"network": "shared"}),
            (env["resources"], {"reuse": "fresh"}),
            (env["resources"], {"vcpus": True}),
            (env, {"trace": False}),
            (hvf, {"hvf_managed": False}),
            (hvf, {"dev": True}),
            (env["profiles"]["VZ"], {"cgroups": True}),
            (hvf["hvf_backend"], {"probes_passed": False}),
            (env["profiles"]["VZ"], {"initrd": "f" * 64}),
            (run["audit"]["VZ"], {"generations": [0, 1, 0]}),
            (run["audit"]["GuardedHVF"], {"final_reserved_mib": 768}),
            (run["audit"]["VZ"], {"distinct_slots": 2}),
            (first, {"first": "GuardedHVF"}),
            (first["VZ"], {"spawn_ms": 20}),
            (first["VZ"], {"execute_ms": float("nan")}),
            (first["GuardedHVF"], {"reclaim_ms": True}),
            (first["GuardedHVF"], {"probe": "mismatch"}),
            (first["GuardedHVF"]["stages_us"], {"Launch": -2}),
            (run["warmups"][0]["VZ"]["stages_us"], {"FrameworkDisk": 6100}),
        ]:
            with self.subTest(bad=bad), patch.dict(obj, bad), self.assertRaises(ValueError):
                summarize([run])

    def test_do_not_pool_different_binaries_traces_or_duplicates(self):
        run = fixture()
        other = copy.deepcopy(run)
        other["environment"]["agentbox_binary"] = "b" * 64
        for item in (other, fixture(True), run):
            with self.assertRaises(ValueError):
                summarize([run, item])
        with self.assertRaisesRegex(ValueError, "duplicate JSON"):
            load(Mock(read_text=Mock(return_value='{"a":{"t":1,"t":2}}')))
