"""Client policy and the offline dependency boundary require no running service."""

import hashlib
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "sdk/python"))

from agentbox import Client, Group, Wheelhouse, compat, tree  # noqa: E402


class MappingTest(unittest.TestCase):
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
