"""Portable project migration is usable without a daemon or a guest."""

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SDK = Path(__file__).resolve().parents[1] / "sdk/python"
sys.path.insert(0, str(SDK))
from agentbox import WorkspaceArchive, tree  # noqa: E402


class Archives(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.project = self.root / "my-app"
        self.project.mkdir()
        self.program = self.project / "test.sh"
        self.program.write_bytes(b"#!/bin/sh\necho success\n")
        self.program.chmod(0o700)
        (self.project / "empty").mkdir()
        (self.project / "emoji-猫").write_bytes(b"\x00\xff")
        self.path = self.root / "saved.abxt"

    def test_roundtrip_and_no_overwrite(self):
        archive = WorkspaceArchive.pack(self.project)
        self.assertEqual(archive.count, 4)
        archive.write(self.path)
        self.assertEqual(self.path.stat().st_mode & 0o077, 0)
        same = WorkspaceArchive.read(self.path, sha256=archive.sha256)
        self.assertEqual(same, archive)
        self.program.write_bytes(b"edited")
        with self.assertRaises(FileExistsError):
            WorkspaceArchive.pack(self.project).write(self.path)
        self.assertEqual(self.path.read_bytes(), archive.data)
        target = self.root / "new"
        same.extract(target)
        self.assertEqual(WorkspaceArchive.pack(target), archive)
        self.assertTrue(os.access(target / "test.sh", os.X_OK))
        with self.assertRaises(FileExistsError):
            same.extract(target)
        self.assertFalse(any(self.root.glob(".agentbox-*")))

    def test_decline_wrong_bytes_or_types(self):
        archive = WorkspaceArchive.pack(self.project)
        with self.assertRaises(ValueError):
            WorkspaceArchive.pack(self.program)
        with self.assertRaises(ValueError):
            WorkspaceArchive(tree.pack(self.program))
        with self.assertRaises(TypeError):
            WorkspaceArchive(bytearray(archive.data))
        archive.write(self.path)
        with self.assertRaises(ValueError):
            WorkspaceArchive.read(self.path, sha256="0" * 64)
        alias = self.root / "alias"
        alias.symlink_to(self.path)
        with self.assertRaises(OSError):
            WorkspaceArchive.read(alias, sha256=archive.sha256)
        for data in (archive.data[:-1], b"", b"X" + archive.data[1:]):
            self.path.write_bytes(data)
            with self.assertRaises(ValueError):
                WorkspaceArchive.read(self.path, sha256=hashlib.sha256(data).hexdigest())

    def test_offline_cli(self):
        def run(*args):
            return json.loads(
                subprocess.check_output(
                    [sys.executable, "-m", "agentbox", *args], env={"PYTHONPATH": str(SDK)}
                )
            )

        result = run("workspace-pack", self.project, self.path)
        extracted = self.root / "checkout"
        self.assertEqual(
            run(
                "workspace-verify", self.path, "--sha256", result["sha256"], "--extract", extracted
            ),
            result,
        )
        self.assertEqual(WorkspaceArchive.pack(extracted).summary(), result)
