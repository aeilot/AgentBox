"""Tree format and atomic destination semantics on the SDK platform."""

import errno
import hashlib
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "sdk/python"))
from agentbox import tree  # noqa: E402


def encoded(*items):
    data = bytearray(tree.MAGIC)
    for name, kind, payload in items:
        data.extend(tree.HEADER.pack(len(name), kind, len(payload)))
        data.extend(name)
        data.extend(payload)
    return bytes(data) + hashlib.sha256(data).digest()


class Trees(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.app = self.root / "app"
        self.app.mkdir()
        (self.app / "empty").mkdir()
        (self.app / "zero").touch()
        (self.app / "源").write_bytes(bytes(range(256)))
        (self.app / "源").chmod(0o755)

    def test_preserve_data_and_executable_bit(self):
        data = tree.pack(self.app)
        self.assertEqual(data, tree.pack(self.app))
        out = self.root / "out"
        out.mkdir()
        tree.publish(data, out)
        self.assertEqual(tree.pack(out / "app"), data)
        self.assertEqual((out / "app/源").stat().st_mode & 0o777, 0o700)
        with self.assertRaises(FileExistsError):
            tree.publish(data, out)
        self.assertEqual(list(out.iterdir()), [out / "app"])
        tree.publish(tree.pack(self.app / "zero"), self.root / "empty")
        self.assertEqual((self.root / "empty").read_bytes(), b"")

    def test_validation_precedes_publish(self):
        root = (b"app", 0, b"")
        cases = [
            b"",
            b"partial",
            tree.pack(self.app)[:-1],
            encoded(root, (b"app/../a", 1, b"")),
            encoded(root, (b"app//a", 1, b"")),
            encoded(root, (b"/absolute", 1, b"")),
            encoded(root, (b"app/link", 3, b"")),
            encoded(root, (b"other", 1, b"")),
            encoded(root, (b"app/a", 1, b""), (b"app/a/b", 1, b"")),
            encoded(root, root),
            encoded((b"name", 0, b"content")),
        ]
        for data in cases:
            with self.subTest(size=len(data)), self.assertRaises(ValueError):
                tree.publish(data, self.root / "out")
        self.assertEqual(list(self.root.iterdir()), [self.app])

    def test_regular_files_only_and_limits(self):
        special = self.app / "special"
        special.symlink_to(self.root)
        with self.assertRaises(ValueError):
            tree.pack(self.app)
        special.unlink()
        os.mkfifo(special)
        with self.assertRaises(ValueError):
            tree.pack(self.app)
        special.unlink()
        with special.open("wb") as file:
            file.truncate(tree.MAX_FILE + 1)
        with self.assertRaises(ValueError):
            tree.pack(self.app)
        special.unlink()
        with patch.object(tree, "MAX_ENTRIES", 2), self.assertRaises(ValueError):
            tree.pack(self.app)
        with patch.object(tree, "MAX_BYTES", 40), self.assertRaises(ValueError):
            tree.pack(self.app)

    def test_full_destination_removes_staging(self):
        with (
            patch.object(tree, "rename_new", side_effect=OSError(errno.ENOSPC, "full")),
            self.assertRaises(OSError),
        ):
            tree.publish(tree.pack(self.app), self.root / "copy")
        self.assertEqual(list(self.root.iterdir()), [self.app])
