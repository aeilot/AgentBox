"""Check VZ guest transitions and build policy without Apple hardware."""

import errno
import gzip
import importlib.util
import io
import json
import select
import stat
import struct
import sys
import tarfile
import tempfile
import unittest
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call, mock_open, patch

from guest.apple import AppleSupervisor, restored_port, runtime_layer
from guest.guest import PROTOCOL

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
from apple_init import DYNAMIC, HEADER, INTERP, LOAD, RELRO, SEGMENT, STACK, validate_init  # noqa: E402
from apple_layer import partition  # noqa: E402
from build_apple_kernel import LAYER_DRIVERS, REQUIRED, verify_config  # noqa: E402
from build_guest import Archive, cache_stdlib, digest, pinned_apple_kernel  # noqa: E402
from link_apple_init import arguments  # noqa: E402
from report_apple_bench import (  # noqa: E402
    NAMES,
    PAYLOAD_HASH,
    archive_timings,
    cold_timing,
    restore_timing,
    summarize,
    summarize_suite,
)


class NativeInit(unittest.TestCase):
    @staticmethod
    def executable(*, kind=3, arch=183, flags=5, stack=6, tag=DYNAMIC, dependency=0, relro=16):
        size = HEADER.size + SEGMENT.size * 4
        return b"".join(
            (
                HEADER.pack(
                    b"\x7fELF\x02\x01\x01",
                    kind,
                    arch,
                    1,
                    size,
                    HEADER.size,
                    0,
                    0,
                    HEADER.size,
                    SEGMENT.size,
                    4,
                    0,
                    0,
                    0,
                ),
                SEGMENT.pack(LOAD, flags, 0, 0, 0, size + 16, size + 16, 1),
                SEGMENT.pack(STACK, stack, 0, 0, 0, 0, 0, 1),
                SEGMENT.pack(RELRO, 4, size, size, 0, 16, relro, 1),
                SEGMENT.pack(tag, 4, size, size, 0, 16, 16, 1),
                struct.pack("<QQ", dependency, 0),
            )
        )

    def test_require_static_arm64_pie_with_relro(self):
        validate_init(self.executable())
        for changes in (
            dict(arch=62),
            dict(kind=2),
            dict(flags=7),
            dict(flags=4),
            dict(stack=7),
            dict(tag=INTERP),
            dict(dependency=1),
            dict(dependency=22),
            dict(relro=0),
        ):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                validate_init(self.executable(**changes))
        with self.assertRaises(ValueError):
            validate_init(self.executable()[:-1])

    def test_linker_requires_known_musl_objects(self):
        directory = Path("/lib/aarch64-unknown-linux-musl/self-contained")
        files = [str(directory / f) for f in ("crt1.o", "crtbegin.o", "crtend.o")]
        linked = arguments(["-flavor", "gnu", "-static", *files])
        self.assertIn(str(directory / "rcrt1.o"), linked)
        self.assertIn("-pie", linked)
        self.assertIn("noexecstack", linked)
        for args in (files, ["-static", *files[1:]], ["-static", *files, files[1]]):
            with self.assertRaises(ValueError):
                arguments(args)


class PortTransition(unittest.TestCase):
    def setUp(self):
        with patch("guest.guest.port", return_value=42):
            self.worker = AppleSupervisor()
        self.addCleanup(self.worker.events.close)
        self.worker.send = Mock()
        self.worker.prepared = True
        self.worker.control = Mock(side_effect=self.accept)
        self.mounted = self.enterContext(patch("guest.apple.os.path.ismount", return_value=False))
        self.closed = self.enterContext(patch("guest.apple.os.close"))
        self.opened = self.enterContext(patch("guest.apple.restored_port", return_value=43))
        self.poll = self.enterContext(patch("guest.apple.select.poll")).return_value.poll

    def accept(self):
        self.worker.epoch = "a" * 32

    def test_only_one_reconnect_and_fresh_greeting(self):
        self.poll.side_effect = [[(42, select.POLLHUP)], [], [(43, select.POLLIN)]]
        self.worker.handshake()
        self.closed.assert_called_once_with(42)
        self.opened.assert_called_once_with(42)
        self.assertEqual(self.worker.channel, 43)
        self.assertEqual(
            self.worker.send.call_args_list,
            [
                call("ready", version=PROTOCOL, reconnect=True, runtime_layer=False),
                call("ready", version=PROTOCOL, restored=True),
            ],
        )
        self.worker.control.assert_called_once_with()

    def test_no_old_bytes_cross_a_hangup(self):
        self.poll.return_value = [(42, select.POLLHUP | select.POLLIN)]
        with patch("guest.apple.os.read", return_value=b"x"), self.assertRaises(ValueError):
            self.worker.handshake()
        self.worker.control.assert_not_called()
        self.opened.assert_not_called()

    def test_no_reconnect_before_prepare_or_after_a_partial_frame_or_probe(self):
        self.poll.return_value = [(42, select.POLLHUP)]
        for field, value in (("prepared", False), ("buffer", b"partial"), ("probe", "1" * 32)):
            with patch.object(self.worker, field, value), self.assertRaises(EOFError):
                self.worker.handshake()
        self.opened.assert_not_called()

    def test_second_hangup_fails_closed(self):
        self.poll.return_value = [(42, select.POLLHUP)]
        with self.assertRaises(EOFError):
            self.worker.handshake()
        self.opened.assert_called_once_with(42)


class ActivePort(unittest.TestCase):
    def setUp(self):
        with patch("guest.guest.port", return_value=42):
            self.worker = AppleSupervisor()
        self.addCleanup(self.worker.events.close)
        self.worker.epoch = "e" * 32
        self.worker.handle = Mock()
        self.read = self.enterContext(patch("guest.guest.os.read", return_value=b""))
        self.poll = self.enterContext(patch("guest.apple.select.poll")).return_value.poll

    def test_empty_packet_between_pages_preserves_the_partial_frame(self):
        self.read.side_effect = [b'{"test":"', b"", b'payload"}\n']
        self.poll.return_value = [(42, select.POLLIN)]
        self.worker.control()
        self.worker.control()
        self.worker.handle.assert_not_called()
        self.worker.control()
        self.worker.handle.assert_called_once_with({"test": "payload"})
        self.assertEqual(self.worker.channel, 42)
        self.assertFalse(self.worker.empty_packet)

    def test_disconnects_and_repeated_empty_reads_are_fatal(self):
        for flags in (
            select.POLLHUP,
            select.POLLIN | select.POLLHUP,
            select.POLLERR,
            select.POLLNVAL,
        ):
            self.poll.return_value = [(42, flags)]
            with self.subTest(flags=flags), self.assertRaises(EOFError):
                self.worker.control()
        self.poll.return_value = []
        self.worker.control()
        with self.assertRaises(EOFError):
            self.worker.control()

    def test_zero_reads_cannot_cross_a_lease_boundary(self):
        for state in (dict(epoch=None), dict(quiesced=True)):
            with patch.multiple(self.worker, **state), self.assertRaises(EOFError):
                self.worker.control()
        self.poll.assert_not_called()


class DeviceReplacement(unittest.TestCase):
    def setUp(self):
        self.old = dict(st_mode=stat.S_IFCHR, st_dev=1, st_rdev=7, st_ino=13)
        self.new = dict(self.old, st_ino=26)
        self.open = self.enterContext(patch("guest.apple.os.open", return_value=43))
        self.stat = self.enterContext(patch("guest.apple.os.fstat"))
        self.close = self.enterContext(patch("guest.apple.os.close"))
        self.sleep = self.enterContext(patch("guest.apple.time.sleep"))

    def test_waits_for_driver_registration(self):
        self.stat.side_effect = [SimpleNamespace(**self.old), SimpleNamespace(**self.new)]
        self.open.side_effect = [OSError(errno.ENXIO, ""), FileNotFoundError(errno.ENOENT, ""), 43]
        self.assertEqual(restored_port(42), 43)
        self.assertEqual(self.sleep.call_count, 2)
        self.close.assert_not_called()

    def test_rejects_old_or_different_devices(self):
        for change in [
            dict(st_ino=13),
            dict(st_dev=2),
            dict(st_rdev=8),
            dict(st_mode=stat.S_IFREG),
        ]:
            self.stat.side_effect = [
                SimpleNamespace(**self.old),
                SimpleNamespace(**(self.new | change)),
            ]
            with self.assertRaises(ValueError):
                restored_port(42)
            self.close.assert_called_with(43)
        self.sleep.assert_not_called()

    def test_other_errors_and_timeout_are_fatal(self):
        self.open.side_effect = PermissionError(errno.EACCES, "")
        with self.assertRaises(PermissionError):
            restored_port(42)
        self.open.side_effect = OSError(errno.ENXIO, "")
        with patch("guest.apple.time.monotonic", side_effect=[0, 1]), self.assertRaises(OSError):
            restored_port(42)
        self.sleep.assert_not_called()


class KernelPolicy(unittest.TestCase):
    def test_lz4_requires_legacy_framing_and_a_verified_roundtrip(self):
        fs = Archive()
        fs.add("hello", b"world")
        packed = b"\x02\x21\x4c\x18payload"
        with (
            patch("build_guest.shutil.which", return_value="/opt/lz4"),
            patch("build_guest.subprocess.run") as run,
        ):
            run.side_effect = [Mock(stdout=packed), Mock(stdout=fs.newc())]
            self.assertEqual(fs.pack_lz4(), packed)
            run.side_effect = [Mock(stdout=b"unknown")]
            with self.assertRaises(ValueError):
                fs.pack_lz4()
            run.side_effect = [Mock(stdout=packed), Mock(stdout=b"changed")]
            with self.assertRaises(ValueError):
                fs.pack_lz4()

    def test_seed_profile_requires_the_dedicated_kernel_and_entropy_devices(self):
        flags = (
            *REQUIRED,
            *LAYER_DRIVERS,
            "HW_RANDOM",
            "KFENCE",
            "CRYPTO_JITTERENTROPY",
            "HIGH_RES_TIMERS",
            "RD_LZ4",
            "VMGENID",
        )
        data = "".join(f"CONFIG_{name}=y\n" for name in flags).encode()
        data += b'CONFIG_ARCH_MMAP_RND_BITS=28\nCONFIG_LOCALVERSION="-agentbox-vzseed1"\n'
        verify_config(data, runtime_layer=True, vz_boot_seed=True)
        for entry in (b"vzseed1", b"HW_RANDOM=", b"CRYPTO_JITTERENTROPY", b"KFENCE", b"VMGENID"):
            with self.assertRaises(ValueError):
                verify_config(
                    data.replace(entry, b"missing"), runtime_layer=True, vz_boot_seed=True
                )

    def test_config_requires_drivers_hardening_and_entropy(self):
        flags = ["CONFIG_" + name + "=y" for name in REQUIRED]
        flags.append("CONFIG_ARCH_MMAP_RND_BITS=28")
        valid = "\n".join(flags).encode()
        verify_config(valid)
        for setting in (b"HW_RANDOM_VIRTIO", b"FORTIFY_SOURCE", b"RANDOMIZE_BASE", b"MEMCG"):
            with self.assertRaises(ValueError):
                verify_config(valid.replace(setting + b"=y", setting + b"=n"))
        with self.assertRaises(ValueError):
            verify_config(valid + b"\nCONFIG_MODULES=y")
        with self.assertRaises(ValueError):
            verify_config(valid.replace(b"BITS=28", b"BITS=18"))
        layered = valid + b"".join(f"\nCONFIG_{flag}=y".encode() for flag in LAYER_DRIVERS)
        verify_config(layered, runtime_layer=True)
        with self.assertRaises(ValueError):
            verify_config(layered)
        with self.assertRaises(ValueError):
            verify_config(layered.replace(b"SQUASHFS_ZSTD", b"X"), runtime_layer=True)
        with self.assertRaises(ValueError):
            verify_config(layered + b"\nCONFIG_EXT4_FS=y", runtime_layer=True)

    def test_kernel_header_and_expected_digest_are_independent(self):
        with tempfile.TemporaryDirectory() as folder:
            image = Path(folder) / "Image"
            good = bytes(56) + b"ARM\x64" + bytes(452)
            image.write_bytes(good)
            self.assertEqual(pinned_apple_kernel(image, digest(good)), good)
            with self.assertRaises(ValueError):
                pinned_apple_kernel(image, "0" * 64)
            image.write_bytes(bytes(512))
            with self.assertRaises(ValueError):
                pinned_apple_kernel(image, digest(bytes(512)))

    def test_stored_blocks_preserve_the_archive(self):
        fs = Archive()
        fs.add("x", b"abc" * 65536)
        self.assertEqual(gzip.decompress(fs.pack(level=0)), gzip.decompress(fs.pack()))
        self.assertEqual(fs.pack(), fs.pack(level=6))


class RuntimeLayer(unittest.TestCase):
    def test_compact_layer_keeps_boot_bytecode_and_moves_sources(self):
        fs = Archive()
        root = "usr/lib/python3.12/encodings/"
        hot = root + "__pycache__/utf_8.cpython-312.pyc"
        for name in ("utf_8.py", "gb18030.py"):
            fs.add(root + name, b"original")
        fs.add(hot, b"original")
        fs.add("agentbox/guest.py", b"supervisor")
        archive = io.BytesIO()
        partition(fs, archive, compact=True)
        self.assertEqual(fs.entries[hot][1], b"original")
        self.assertEqual(fs.entries["agentbox/guest.py"][1], b"supervisor")
        with tarfile.open(fileobj=io.BytesIO(archive.getvalue())) as layer:
            moved = ["lib/python3.12/encodings/gb18030.py", "lib/python3.12/encodings/utf_8.py"]
            self.assertEqual(layer.getnames(), moved)
            for name in moved:
                self.assertEqual(layer.extractfile(name).read(), b"original")
                self.assertEqual(fs.entries["usr/" + name][1], ("/runtime/" + name).encode())

    def test_only_a_sealed_compact_image_skips_the_source_check(self):
        for checked, flags in ((True, 3), (False, 1)):
            fs = Archive()
            name = "usr/lib/python3.12/json/__init__.py"
            fs.add(name, b"answer = 42\n")
            cache_stdlib(fs, apple=True, **({} if checked else {"checked": False}))
            data = fs.entries["usr/lib/python3.12/json/__pycache__/__init__.cpython-312.pyc"][1]
            self.assertEqual(struct.unpack("<I", data[4:8])[0], flags)
            self.assertEqual(data[8:16], importlib.util.source_hash(b"answer = 42\n"))

    def test_only_cold_regular_files_move_and_remain_byte_identical(self):
        fs = Archive()
        fs.add("usr/lib/python3.12/os.py", b"hot")
        fs.add("usr/lib/python3.12/sqlite3/__init__.py", b"cold")
        fs.add("agentbox/guest.py", b"supervisor")
        fs.symlink("usr/bin/python", "python3")
        archive = io.BytesIO()
        partition(fs, archive)
        self.assertEqual(fs.entries["usr/lib/python3.12/os.py"][1], b"hot")
        self.assertEqual(fs.entries["agentbox/guest.py"][1], b"supervisor")
        self.assertEqual(fs.entries["usr/bin/python"][1], b"python3")
        path = "lib/python3.12/sqlite3/__init__.py"
        mode, target = fs.entries["usr/" + path]
        self.assertTrue(stat.S_ISLNK(mode))
        self.assertEqual(target, ("/runtime/" + path).encode())
        archive.seek(0)
        with tarfile.open(fileobj=archive) as tar:
            self.assertEqual(tar.getnames(), [path])
            self.assertEqual(tar.extractfile(path).read(), b"cold")

    def test_mount_must_be_the_read_only_device(self):
        mount = "/dev/vda /runtime squashfs ro,nosuid,nodev 0 0\n"
        with patch("guest.apple.os.path.ismount", return_value=True):
            with patch("builtins.open", mock_open(read_data=mount)):
                self.assertTrue(runtime_layer())
            for option in ["ro", "nosuid", "nodev", "/dev/vda", "squashfs"]:
                with (
                    patch("builtins.open", mock_open(read_data=mount.replace(option, "bad"))),
                    self.assertRaises(ValueError),
                ):
                    runtime_layer()


class BenchmarkAccounting(unittest.TestCase):
    def test_old_archives_are_timings_only(self):
        folder = Path(__file__).resolve().parents[1] / "docs/evidence/apple-containerization"
        for name, expected in [("none", 410.068), ("fresh", 34.4255), ("global", 248.1055)]:
            data = json.loads((folder / f"{name}.json").read_text())
            with self.assertRaisesRegex(ValueError, "missing isolation"):
                summarize(data)
            report = archive_timings(data)
            self.assertEqual(report["scope"], "timings_only")
            self.assertAlmostEqual(report["AgentBox"]["median_ms"], expected)
            if name == "fresh":
                self.assertAlmostEqual(report["median_refill_wait_ms"], 447.5855)
            data["samples"][0]["AgentBox"]["probe"] = "wrong"
            with self.assertRaisesRegex(ValueError, "workload result"):
                archive_timings(data)
        with self.assertRaisesRegex(ValueError, "original Containerization"):
            archive_timings(self.run_data)

    def setUp(self):
        self.env = dict(
            mode="cycle",
            sharing="exclusive",
            network="none",
            vcpus=1,
            guest_memory="512MiB",
            kernel="k",
            initrd="r",
            guest="sha256:" + sha256(b"k:r").hexdigest(),
            boxlite_source="create",
            boxlite_vmm="libkrun",
            leases_per_turn=2,
            starting_slots=0,
            starting_reserved_mib=0,
            first_per_turn=["AgentBox"],
            final_slots=0,
            final_reserved_mib=0,
            group_changes=1,
            measured_slot_count=1,
            initial_prepare_ms=0,
            measured_generations=[0, 1],
            verified_resets_including_warmup=1,
        )
        probe = f"3.12.16 {'1' * 64} 65534 {PAYLOAD_HASH}"
        first = dict(spawn_ms=120, execute_ms=10, reclaim_ms=40, probe=probe)
        last = dict(spawn_ms=2, execute_ms=12, reclaim_ms=6, probe=probe, handoff_ms=54)
        self.run_data = dict(
            environment=self.env,
            warmups=[{name: dict(first) for name in NAMES}],
            samples=[{name: dict(row) for name in NAMES} for row in (first, last)],
        )

    def test_charges_first_and_last_and_omits_warmup(self):
        result = summarize(self.run_data)
        self.assertEqual(result["AgentBox"]["sum_ms"], 190)
        self.assertEqual(result["AgentBox"]["median_handoff_ms"], 54)
        self.assertNotIn("modeled_first_cheaper_batch", result)

    def test_guarded_run_requires_complete_pins_and_matching_profile(self):
        report = dict(
            protocol=1,
            version="0.1.0",
            libraries=28,
            confinement="seatbelt-v1",
            probes_passed=True,
            runtime_sha256="c" * 64,
            qemu_sha256="a" * 64,
            policy_sha256="b" * 64,
        )
        self.env.update(
            schema=2,
            host_build="26A100",
            agentbox_accel="hvf-guarded",
            qemu_sha256="a" * 64,
            hvf_policy_sha256="b" * 64,
            hvf_managed=False,
            hvf_backend_sha256="d" * 64,
            hvf_backend=report,
        )
        summarize(self.run_data)
        for change in (
            dict(hvf_managed=True),
            dict(hvf_backend_sha256=None),
            dict(hvf_backend=dict(report, policy_sha256="e" * 64)),
            dict(hvf_backend=dict(report, probes_passed=False)),
            dict(hvf_backend=dict(report, protocol=True)),
            dict(hvf_backend=dict(report, libraries=-1)),
            dict(hvf_backend=dict(report, runtime_sha256=None)),
            dict(hvf_backend=None, hvf_backend_sha256=None),
        ):
            with self.subTest(change=change), self.assertRaises(ValueError):
                summarize(dict(self.run_data, environment=self.env | change))

    def test_full_batch_checks_every_handoff_and_excludes_inspection(self):
        self.env.update(
            agentbox_accel="hvf-guarded",
            qemu_sha256="a" * 64,
            hvf_policy_sha256="b" * 64,
            contiguous=True,
            leases_per_turn=3,
            boxlite_first=True,
            first_per_turn=["BoxLite"],
            wall_ms=dict(AgentBox=212, BoxLite=220),
            boxlite_inspect_ms=[1, 2, 3],
            group_changes=2,
            measured_generations=[0, 1, 2],
            verified_resets_including_warmup=2,
        )
        samples = self.run_data["samples"]
        samples.append({name: dict(row, handoff_ms=20) for name, row in samples[-1].items()})
        result = summarize(self.run_data)
        self.assertEqual(result["BoxLite"]["wall_excluding_inspection_ms"], 214)
        self.assertEqual(result["agentbox_wall_saved_pct"], 0.93)
        self.assertEqual(result["agentbox_faster_handoffs"], 0)
        for key, invalid in [
            ("wall_ms", dict(AgentBox=212, BoxLite=214)),
            ("wall_ms", dict(AgentBox=209, BoxLite=230)),
            ("boxlite_inspect_ms", [1, 2]),
            ("leases_per_turn", 2),
            ("boxlite_first", False),
            ("qemu_sha256", ""),
            ("hvf_policy_sha256", None),
            ("apple_worker", "c" * 64),
        ]:
            with (
                self.subTest(key=key),
                patch.dict(self.env, {key: invalid}),
                self.assertRaises(ValueError),
            ):
                summarize(self.run_data)
        del samples[2]["AgentBox"]["handoff_ms"]
        with self.assertRaisesRegex(ValueError, "incorrect handoff"):
            summarize(self.run_data)

    def test_cold_trace_excludes_warmup_and_subtracts_nested_stages(self):
        self.env.update(mode="none", agentbox_accel="apple", leases_per_turn=1)
        self.run_data["samples"][1]["AgentBox"]["spawn_ms"] = 130
        self.run_data["samples"][1]["BoxLite"]["spawn_ms"] = 140
        trace = self.run_data["cold_stages_including_warmup"] = []
        for start in (90_000, 70_000, 80_000):
            trace.append(
                dict(
                    AgentBox_us=dict(
                        Launch=1000,
                        BootVerify=50,
                        ImageVerify=5000,
                        Ready=100_000,
                        FrameworkConfigure=4000,
                        FrameworkStart=start,
                        PrepareWrite=1,
                        Prepared=2,
                        ProbeWrite=3,
                        Probe=4,
                        VerifyWrite=5,
                        Verify=6,
                        Pause=7,
                    ),
                    BoxLite_ms=dict(
                        stage_box_spawn_ms=3, guest_boot_duration_ms=95, stage_container_init_ms=10
                    ),
                )
            )
        result = cold_timing(self.run_data)
        self.assertEqual(result["AgentBox"]["remaining_ready"], 21)
        self.assertAlmostEqual(sum(result["AgentBox"].values()), 125)
        self.assertEqual(sum(result["BoxLite"].values()), 130)
        for row in trace:
            row["AgentBox_us"].update(
                FrameworkDispatch=120, FrameworkSubmit=350, FrameworkContinuation=30
            )
        self.env["runtime_layer"] = None
        split = cold_timing(self.run_data)["AgentBox"]
        self.assertEqual(split["callback_wait"], 74.5)
        self.assertAlmostEqual(sum(split.values()), 125)
        self.env["runtime_layer"] = "a" * 64
        with self.assertRaisesRegex(ValueError, "unexpected"):
            cold_timing(self.run_data)
        for row in trace:
            row["AgentBox_us"]["FrameworkDisk"] = 3000
        split = cold_timing(self.run_data)["AgentBox"]
        self.assertEqual(split["configure_other"], 1)
        self.assertAlmostEqual(sum(split.values()), 125)
        for key, bad in (
            ("FrameworkSubmit", 90_000),
            ("FrameworkDisk", 4100),
            ("FrameworkDispatch", True),
        ):
            with (
                self.subTest(key=key),
                patch.dict(trace[1]["AgentBox_us"], {key: bad}),
                self.assertRaises(ValueError),
            ):
                cold_timing(self.run_data)
        with patch.dict(trace[1]["AgentBox_us"]):
            del trace[1]["AgentBox_us"]["FrameworkSubmit"]
            with self.assertRaisesRegex(ValueError, "unexpected"):
                cold_timing(self.run_data)
        trace[1]["AgentBox_us"]["FrameworkStart"] = 99_000
        with self.assertRaisesRegex(ValueError, "nested"):
            cold_timing(self.run_data)
        trace.pop()
        with self.assertRaisesRegex(ValueError, "incomplete"):
            cold_timing(self.run_data)

    def test_trace_excludes_warmup_and_counts_native_load_only_once(self):
        self.env["mode"] = "global"
        trace = self.run_data["apple_stages_us_including_warmup"] = []
        for duration in (99000, 31000, 4000):
            trace.extend(
                [
                    ("Digest", 500),
                    ("FrameworkRestore", duration),
                    ("PortAttach", 20),
                    ("Load", duration + 50),
                    ("Reconnect", 100),
                ]
            )
        report = restore_timing(self.run_data)
        self.assertEqual(report["median_framework_restore_ms"], 17.5)
        self.assertEqual(report["median_reclaim_outside_restore_ms"], 5.5)
        self.assertAlmostEqual(report["framework_share_of_reclaim_pct"], 3500 / 46, places=4)
        trace[-2] = ("Load", 4000)
        with self.assertRaisesRegex(ValueError, "invalid nested trace"):
            restore_timing(self.run_data)
        del trace[-2]
        with self.assertRaisesRegex(ValueError, "incomplete Load trace"):
            restore_timing(self.run_data)

    def test_balanced_suite_refuses_mixed_builds_or_missing_reverse_order(self):
        def trial(mode, n, reverse):
            cycle = mode == "cycle"
            batch = n != 12
            env = dict(
                self.env,
                mode=mode,
                host="mac",
                cpu="M4",
                arch="arm64",
                host_cpus=10,
                host_memory=24 << 30,
                agentbox_accel="apple",
                harness="runner",
                agentbox_policy=f"{mode}-{n}",
                agentbox_binary="daemon",
                apple_worker="worker",
                qemu_sha256=None,
                hvf_policy_sha256=None,
                command="probe",
                boxlite="baseline",
                boxlite_oci="oci",
                boxlite_starting_boxes=0,
                boxlite_final_boxes=0,
                leases_per_turn=n if batch else 1,
                contiguous=batch,
                boxlite_first=reverse,
                first_per_turn=[NAMES[reverse]] if batch else list(NAMES) * 6,
                group_changes=n - 1,
                measured_slot_count=1 if cycle else n,
                measured_generations=list(range(n)) if cycle else [0] * n,
                verified_resets_including_warmup=n - 1 if cycle else 0,
            )
            if batch:
                env.update(wall_ms=dict(AgentBox=n * 7, BoxLite=n * 8), boxlite_inspect_ms=[1] * n)
            warmups = self.run_data["warmups"]
            row = dict(
                spawn_ms=4, execute_ms=1, reclaim_ms=2, probe=warmups[0]["AgentBox"]["probe"]
            )
            samples = [
                {name: dict(row, handoff_ms=7) if batch and i else row for name in NAMES}
                for i in range(n)
            ]
            return dict(environment=env, warmups=warmups, samples=samples)

        trials = [trial("none", 12, False)] + [
            trial(mode, n, order)
            for n in (2, 4, 8)
            for mode in ("none", "cycle")
            for order in (False, True)
        ]
        self.assertEqual(len(summarize_suite(trials)["batches"]), 6)
        with self.assertRaisesRegex(ValueError, "duplicate trial"):
            summarize_suite([*trials[:-1], trials[-2]])
        with self.assertRaisesRegex(ValueError, "duplicate trial"):
            summarize_suite(trials * 2)
        with self.assertRaisesRegex(ValueError, "expected one cold"):
            summarize_suite(trials[:-1])
        for key in ("agentbox_binary", "agentbox_policy", "boxlite", "command", "cpu"):
            with (
                patch.dict(trials[-1]["environment"], {key: "other"}),
                self.assertRaises(ValueError),
            ):
                summarize_suite(trials)

    def test_model_includes_retirement_and_honors_the_observed_cap(self):
        self.env.update(
            leases_per_turn=1,
            first_per_turn=list(NAMES) * 2,
            measured_generations=[0, 1, 2, 3],
            verified_resets_including_warmup=3,
            group_changes=3,
        )
        probe = self.run_data["warmups"][0]["AgentBox"]["probe"]

        def row(cost):
            return dict(spawn_ms=cost - 2, execute_ms=1, reclaim_ms=1, probe=probe)

        self.run_data["samples"] = [
            dict(AgentBox=row(t), BoxLite=row(85)) for t in [170, 50, 50, 20]
        ]
        self.assertEqual(summarize(self.run_data)["modeled_first_cheaper_batch"], 3)
        self.run_data["samples"][0]["AgentBox"] = row(300)
        self.assertIsNone(summarize(self.run_data)["modeled_first_cheaper_batch"])

    def test_restores_are_charged_exactly_once_in_the_correct_phase(self):
        self.env.update(
            boxlite_source="snapshot",
            boxlite_snapshot_ms=20,
            boxlite_restores_ms=[30],
        )
        result = summarize(self.run_data)["BoxLite"]
        self.assertEqual(result["sum_ms"], 190)
        self.assertEqual(result["median_restore_ms"], 30)
        for restores in ([], [1, 2], [41], [0], [float("nan")]):
            with patch.dict(self.env, boxlite_restores_ms=restores), self.assertRaises(ValueError):
                summarize(self.run_data)
        self.env.update(
            boxlite_source="clone-restore",
            boxlite_seed_create_stop_ms=95,
            boxlite_seed_remove_ms=3,
        )
        with self.assertRaisesRegex(ValueError, "restore outside phase"):
            summarize(self.run_data)
        self.env["boxlite_restores_ms"] = [1]
        self.assertEqual(summarize(self.run_data)["BoxLite"]["sum_ms"], 190)
        self.env["boxlite_snapshot_ms"] = 26
        with self.assertRaisesRegex(ValueError, "snapshot creation"):
            summarize(self.run_data)

    def test_rejects_invalid_report_boundaries(self):
        for field, value in [
            ("initial_prepare_ms", 10),
            ("starting_slots", 1),
            ("final_reserved_mib", 768),
            ("measured_generations", [0, 0]),
            ("runtime_layer", "missing"),
            ("verified_resets_including_warmup", 0),
            ("group_changes", 0),
            ("boxlite_final_boxes", 1),
        ]:
            with (
                self.subTest(field=field),
                patch.dict(self.env, {field: value}),
                self.assertRaises(ValueError),
            ):
                summarize(self.run_data)
        for field, value in [("handoff_ms", 53), ("execute_ms", -1), ("probe", "wrong")]:
            row = self.run_data["samples"][1]["BoxLite"]
            with (
                self.subTest(field=field),
                patch.dict(row, {field: value}),
                self.assertRaises(ValueError),
            ):
                summarize(self.run_data)
