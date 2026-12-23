"""Client policy and the offline dependency boundary require no running service."""

import hashlib
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "sdk/python"))

from agentbox import AgentBoxError, Client, Group, Wheelhouse, compat, tree  # noqa: E402


class CleanupTest(unittest.IsolatedAsyncioTestCase):
    async def test_stop_retries_same_request_after_lost_reply(self):
        group = Group(Client("/unused", ""), dict(id="g", name="g", version=1))
        group.wait_reclaimed = AsyncMock()
        stop = AsyncMock(side_effect=[AgentBoxError("OutcomeUnknown", "lost"), None])
        async with compat.Boxlite(group) as runtime:
            box = compat.SimpleBox(runtime=runtime, name="last")
            agent = SimpleNamespace(stop=stop, group=group, batch_id="batch", id="one")
            runtime._held[box.name] = box._held = compat._Held(agent, (), False)
            with self.assertRaises(AgentBoxError):
                await box.stop()
            with self.assertRaises(RuntimeError):
                await box.exec("true")
            await box.stop()
            await box.stop()
            self.assertEqual(stop.await_count, 2)
            self.assertEqual(stop.await_args_list[0], stop.await_args_list[1])
            group.wait_reclaimed.assert_awaited_once_with("batch")
            self.assertFalse(runtime._held)


class MappingTest(unittest.TestCase):
    def test_low_level_policy(self):
        with self.assertRaises(RuntimeError):
            compat.Boxlite.default()
        for options in ({"overwrite": True}, {"follow_symlinks": True}, {"recursive": False}):
            with self.subTest(options=options), self.assertRaises(ValueError):
                compat.CopyOptions(**options)
        for field in ("rootfs_path", "mounts", "network", "ports"):
            with self.subTest(field=field), self.assertRaises(TypeError):
                compat.BoxOptions(**{field: True})

    def test_explicit_binding(self):
        group = Group(Client("/unused", ""), dict(id="g", name="g", version=1))
        with self.assertRaises(RuntimeError):
            compat.SimpleBox()
        digest = "sha256:" + "0" * 64
        for mapping in ({"alias": "tag"}, {"sha256:other": digest}):
            with self.assertRaises(ValueError):
                compat.Boxlite(group, images=mapping)
        runtime = compat.Boxlite(group, images={"tool": digest})
        for invalid in (
            {"auto_remove": False},
            {"cpus": 0.5},
            {"cpus": True},
            {"working_dir": "/tmp"},
            {"working_dir": "/workspace/../tmp"},
            {"reuse_existing": True},
            {"env": [("A", "one"), ("A", "two")]},
        ):
            with self.subTest(options=invalid), self.assertRaises(ValueError):
                compat.SimpleBox("tool", runtime=runtime, **invalid)
        for field in ("rootfs_path", "mounts", "network", "ports"):
            with self.assertRaises(TypeError):
                compat.SimpleBox(runtime=runtime, **{field: True})


class OfflineTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.pins = {}
        for name in ("pip", "sample_app", "unlisted"):
            file = self.root / f"{name}-1.2-py3-none-any.whl"
            file.write_bytes(name.encode())
            self.pins[file.name] = hashlib.sha256(file.read_bytes()).hexdigest()
        self.source = Wheelhouse(self.root, self.pins)

    def test_only_selected_files_and_exact_version(self):
        data = self.source._pack(("Sample-app==1.2",))
        entries = tree.entries(data)
        self.assertEqual(len(entries), 4)
        self.assertIn(b"sample-app==1.2 --hash=sha256:", data)
        self.assertNotIn(b"unlisted", data)
        for specs in (
            (),
            ("missing",),
            ("pip",),
            ("sample-app==2",),
            ("sample-app", "sample_app"),
            ("https://invalid.example/x",),
            ("../file",),
            ("-r files",),
            ("sample_app>=1",),
        ):
            with self.subTest(packages=specs), self.assertRaises(ValueError):
                self.source._pack(specs)

    def test_checksum_type_and_source(self):
        sample = self.root / "sample_app-1.2-py3-none-any.whl"
        sample.write_bytes(b"changed")
        with self.assertRaisesRegex(ValueError, "checksum"):
            self.source._pack(("sample-app",))
        sample.unlink()
        sample.symlink_to("unlisted-1.2-py3-none-any.whl")
        with self.assertRaises(OSError):
            self.source._pack(("sample-app",))
        for name in (
            "../x-1-py3-none-any.whl",
            "lib-1-cp312-none-linux.whl",
            "pip-2-py3-none-any.whl",
        ):
            with self.assertRaises(ValueError):
                Wheelhouse(self.root, {**self.pins, name: "0" * 64})
