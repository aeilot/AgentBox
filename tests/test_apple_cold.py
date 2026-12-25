"""Negative and clock-boundary tests for the paired cold-start evidence."""

import copy
import sys
import unittest
from hashlib import sha256
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
from build_vz_worker import ENTITLEMENTS, SOURCES  # noqa: E402
from report_apple_bench import COLD_PROOF, PAYLOAD_HASH  # noqa: E402
from report_apple_cold import NAMES, RESOURCES, load, summarize  # noqa: E402

PIN = "a" * 64
EVIDENCE = Path(__file__).resolve().parents[1] / "docs/evidence"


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


def build(worker, source):
    return dict(
        schema=1,
        sha256=worker,
        base_commit="0" * 40,
        modified=[],
        sources=dict.fromkeys(SOURCES, source),
        flags=["-Osize"],
        compiler="Swift 6",
        sdk="27.3 26C57",
        entitlements=ENTITLEMENTS.copy(),
    )


def worker_fixture(trace=False):
    """The same run with a second native worker in place of GuardedHVF."""
    run = fixture(trace)
    env, other = run["environment"], "VZWorkerControl"
    env["comparison"] = "worker"
    vz = env["profiles"]["VZ"]
    vz["worker_build"] = build(PIN, "1" * 64)
    env["profiles"] = {
        "VZ": vz,
        other: dict(
            copy.deepcopy(vz),
            apple_worker="b" * 64,
            agentbox_policy="c" * 64,
            worker_build=build("b" * 64, "2" * 64),
        ),
    }
    del run["audit"]["GuardedHVF"]
    run["audit"]["VZ"]["destroyed"] = 3
    run["audit"][other] = copy.deepcopy(run["audit"]["VZ"])
    for pair in run["warmups"] + run["samples"]:
        if pair["first"] == "GuardedHVF":
            pair["first"] = other
        del pair["GuardedHVF"]
        pair[other] = copy.deepcopy(pair["VZ"])
        pair[other]["spawn_ms"] += 4
    return run


def repin(p, **changed):
    """Change artifacts of a profile together with the identities they imply."""
    p.update(changed)
    image = "sha256:" + sha256(f"{p['kernel']}:{p['initrd']}".encode()).hexdigest()
    p["guest"] = (
        "sha256:" + sha256(f"apple-squashfs-v1:{image}:{p['runtime_layer']}".encode()).hexdigest()
    )
    p["agentbox_policy"] = "e" * 64


def control_fixture(kind, name):
    """The same run against one other daemon or one other guest user space."""
    run = worker_fixture()
    env = run["environment"]
    env["comparison"] = kind
    vz = env["profiles"]["VZ"]
    del vz["worker_build"]
    other = copy.deepcopy(vz)
    if kind == "daemon":
        vz["agentbox_binary"], other["agentbox_binary"] = PIN, "b" * 64
        other["agentbox_policy"] = "e" * 64  # a policy binds its daemon
    else:
        repin(other, initrd="b" * 64)
        other["apple_boot_seed"] = kind != "containerization"
    env["profiles"] = {"VZ": vz, name: other}
    run["audit"][name] = run["audit"].pop("VZWorkerControl")
    for pair in run["warmups"] + run["samples"]:
        if pair["first"] == "VZWorkerControl":
            pair["first"] = name
        pair[name] = pair.pop("VZWorkerControl")
    return run


class SingleChange(unittest.TestCase):
    def test_daemon_control_records_both_binaries_and_nothing_else_moves(self):
        run = control_fixture("daemon", "VZDaemonControl")
        out = summarize([run])
        self.assertEqual(out["comparison"], "daemon")
        self.assertEqual(out["median_ms"]["spawn"]["paired_vz_minus_baseline"], -4)
        env = run["environment"]
        vz, control = env["profiles"].values()
        for obj, bad in [
            (control, {"agentbox_binary": PIN}),
            (control, {"agentbox_binary": "b"}),
            (control, {"agentbox_binary": None}),
            (control, {"apple_worker": "d" * 64}),
            (control, {"agentbox_policy": PIN}),
            (control, {"apple_boot_seed": False}),
            (env, {"agentbox_binary": "d" * 64}),
            (env, {"comparison": "worker"}),
        ]:
            with self.subTest(bad=bad), patch.dict(obj, bad), self.assertRaises(ValueError):
                summarize([run])
        with patch.dict(control), self.assertRaises(ValueError):
            repin(control, initrd="d" * 64)
            summarize([run])
        del vz["agentbox_binary"], control["agentbox_binary"]
        with self.assertRaises(ValueError):
            summarize([run])

    def test_guest_control_fixes_kernel_daemon_and_worker(self):
        run = control_fixture("guest", "VZGuestControl")
        self.assertEqual(summarize([run])["comparison"], "guest")
        control = run["environment"]["profiles"]["VZGuestControl"]
        with patch.dict(control):
            repin(control, runtime_layer="d" * 64)
            self.assertEqual(summarize([run])["comparison"], "guest")
        for bad in (dict(kernel="d" * 64), dict(initrd=PIN), dict(apple_worker="d" * 64)):
            with self.subTest(bad=bad), patch.dict(control), self.assertRaises(ValueError):
                repin(control, **bad)
                summarize([run])


class AppleFramework(unittest.TestCase):
    def test_same_guest_and_full_configuration_are_told_apart(self):
        run = control_fixture("containerization", "Containerization")
        vz, apple = run["environment"]["profiles"].values()
        apple["apple_worker"] = "b" * 64
        full = summarize([run])
        self.assertEqual((full["comparison"], full["same_guest"]), ("containerization", False))
        # Containerization has no boot seed, so a shared guest needs both off.
        repin(apple, initrd=PIN)
        with self.assertRaises(ValueError):
            summarize([run])
        vz["apple_boot_seed"] = False
        self.assertIs(summarize([run])["same_guest"], True)
        for bad in ({"apple_worker": PIN}, {"apple_boot_seed": True}, {"dev": False}):
            with self.subTest(bad=bad), patch.dict(apple, bad), self.assertRaises(ValueError):
                summarize([run])


class WorkerControl(unittest.TestCase):
    def test_report_wins_and_order_for_two_workers(self):
        out = summarize([worker_fixture()])
        self.assertEqual(out["comparison"], "worker")
        self.assertEqual(
            out["median_ms"]["spawn"],
            dict(VZ=127.5, VZWorkerControl=131.5, paired_vz_minus_baseline=-4, vz_wins=2),
        )
        self.assertEqual(
            out["paired_spawn_by_first"],
            {
                "VZ": dict(pairs=1, median_ms=-4, vz_wins=1),
                "VZWorkerControl": dict(pairs=1, median_ms=-4, vz_wins=1),
            },
        )

    def test_reject_unknown_or_confounded_workers(self):
        run = worker_fixture()
        env = run["environment"]
        vz, control = env["profiles"].values()
        same = {k: vz[k] for k in ("apple_worker", "agentbox_policy", "worker_build")}
        image = "sha256:" + sha256(f"{'d' * 64}:{PIN}".encode()).hexdigest()
        kernel = dict(
            kernel="d" * 64,
            guest="sha256:" + sha256(f"apple-squashfs-v1:{image}:{PIN}".encode()).hexdigest(),
        )
        record = control["worker_build"]
        for obj, bad in [
            (control, same),
            (control, {"worker_build": vz["worker_build"]}),
            (control, {"agentbox_policy": PIN}),
            (control, kernel),
            (control, {"dev": 1}),
            (control, {"apple_boot_seed": False}),
            (control, {"worker_build": None}),
            (record, {"sources": vz["worker_build"]["sources"]}),
            (record, {"flags": ["-O"]}),
            (record, {"entitlements": {**ENTITLEMENTS, "com.apple.security.network.client": True}}),
            (record, {"compiler": ""}),
            (env, {"comparison": "kernel"}),
            (env, {"comparison": "guardedhvf"}),
            (env, {"comparison": "other"}),
        ]:
            with self.subTest(bad=bad), patch.dict(obj, bad), self.assertRaises(ValueError):
                summarize([run])
        del env["comparison"]
        with self.assertRaisesRegex(ValueError, "comparison"):
            summarize([run])

    def test_reject_bad_samples_and_ledgers(self):
        run = worker_fixture(True)
        other = run["audit"]["VZWorkerControl"]
        stages = run["samples"][0]["VZWorkerControl"]["stages_us"]
        for obj, bad in [
            (stages, {"FrameworkSubmit": 90000}),
            (stages, {"FrameworkDisk": 7000}),
            (stages, {"FrameworkStart": 108000}),
            (other, {"destroyed": 2}),
            (other, {"destroyed": True}),
            (other, {"resets": 1}),
            (other, {"final_slots": 1}),
            (other, {"final_reserved_mib": 768}),
        ]:
            with self.subTest(bad=bad), patch.dict(obj, bad), self.assertRaises(ValueError):
                summarize([run])
        del other["destroyed"]
        with self.assertRaisesRegex(ValueError, "receipt"):
            summarize([run])

    def test_never_pool_hosts_traces_or_repeated_pairs(self):
        run = worker_fixture()
        host = copy.deepcopy(run)
        host["environment"]["host_memory"] = 2
        host["samples"][0]["VZ"]["spawn_ms"] += 1
        repeat = copy.deepcopy(run)
        repeat["samples"][1]["VZ"]["spawn_ms"] += 1
        for item in (host, repeat, worker_fixture(True)):
            with self.assertRaises(ValueError):
                summarize([run, item])

    def test_archived_kernel_and_backend_runs_still_verify(self):
        study = EVIDENCE / "apple-vz-framework"
        out = summarize([load(study / f"cold-{k}.json") for k in ("ab", "ba")])
        self.assertEqual(out["comparison"], "guardedhvf")
        self.assertEqual(out["median_ms"]["spawn"]["paired_vz_minus_baseline"], 29.0846)
        self.assertEqual(out["paired_spawn_by_first"]["VZ"]["pairs"], 12)
        out = summarize([load(study / f"kernel-{k}.json") for k in ("ab", "ba")])
        self.assertEqual(out["comparison"], "kernel")
        self.assertEqual(out["median_ms"]["spawn"]["vz_wins"], 7)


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
