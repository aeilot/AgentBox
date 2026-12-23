"""Exercise the bounded tmpfs fixture without exhausting a real filesystem."""

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from storage import reserve_inodes


class InodeReservationTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.device = self.root.stat().st_dev

    def counts(self, *values):
        return patch(
            "storage.os.statvfs",
            side_effect=[SimpleNamespace(f_files=256, f_favail=n) for n in values],
        )

    def test_late_release_is_absorbed_before_reporting_full(self):
        with self.counts(3, 1, 0), reserve_inodes(self.root, self.device, 0):
            self.assertEqual(len(list(self.root.iterdir())), 4)
        self.assertFalse(list(self.root.iterdir()))

    def test_overshoot_and_unstable_balances_abort_and_cleanup(self):
        for values in ((4, 1), (3, 256)):
            with self.subTest(values=values), self.counts(*values):
                with self.assertRaisesRegex(RuntimeError, "unstable test mount"):
                    with reserve_inodes(self.root, self.device, 2):
                        self.fail("incorrect pressure target")
                self.assertFalse(list(self.root.iterdir()))

    def test_never_reuse_existing_file(self):
        marker = self.root / "ballast-1"
        marker.write_text("existing")
        with self.counts(3), self.assertRaises(FileExistsError):
            with reserve_inodes(self.root, self.device, 0):
                self.fail("used an existing file")
        self.assertEqual(list(self.root.iterdir()), [marker])
        self.assertEqual(marker.read_text(), "existing")
