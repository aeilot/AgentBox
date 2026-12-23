"""Exercise the same file layout as a deployment, entirely in a temporary directory."""

import hashlib
import json
import os
import re
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "deploy"))
sys.path.insert(0, str(ROOT / "sdk/python"))
import install  # noqa: E402
from agentbox import __version__  # noqa: E402


class Files(unittest.TestCase):
    def setUp(self):
        workspace = tempfile.TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.root = Path(workspace.name)
        self.meta = {"arch": "aarch64", "commit": "a" * 40, "version": "1.0.0"}
        self.files = {name: name.encode() for name in install.FILES}
        self.files["image/digest"] = b"test"
        self.current = self.root / install.CURRENT
        self.config = self.root / "etc/agentbox/host.env"

    def test_release_identity(self):
        rust = tomllib.loads((ROOT / "Cargo.toml").read_text())["package"]
        sdk = tomllib.loads((ROOT / "sdk/python/pyproject.toml").read_text())["project"]
        self.assertEqual(rust["version"], sdk["version"])
        self.assertEqual(__version__, sdk["version"])
        self.assertEqual(sdk["license"], "MIT")
        self.assertEqual(rust["license"], "MIT")
        self.assertEqual(
            (ROOT / "LICENSE").read_bytes(), (ROOT / "sdk/python/LICENSE").read_bytes()
        )

    def test_switch_verify_and_rollback(self):
        first = install.deploy(self.root, self.meta, self.files)
        self.assertEqual(os.readlink(self.current), "releases/" + first)
        self.config.write_text("AGENTBOX_POOL_FLAG=--warm-target=1\n")
        self.assertEqual(install.deploy(self.root, self.meta, self.files), first)
        newer = dict(self.meta, commit="b" * 40)
        other = dict(self.files, agentboxd=b"new")
        with self.assertRaises(ValueError):
            install.deploy(self.root, newer, other)
        install.deploy(self.root, newer, other, switch=True)
        binary = self.current / "agentboxd"
        self.assertEqual(binary.read_bytes(), b"new")
        self.assertTrue(os.access(binary, os.X_OK))
        self.assertEqual(install.deploy(self.root, self.meta, self.files, switch=True), first)
        self.assertEqual(binary.read_bytes(), b"agentboxd")
        self.assertEqual(self.config.read_text(), "AGENTBOX_POOL_FLAG=--warm-target=1\n")
        self.assertEqual(install.deploy(self.root, self.meta, self.files, verify=True), first)
        binary.write_bytes(b"different")
        for verify in [True, False]:
            with self.assertRaises(ValueError):
                install.deploy(self.root, self.meta, self.files, verify=verify)
        self.assertEqual(binary.read_bytes(), b"different")

    def test_keep_unmanaged_files(self):
        binary = self.root / "etc/systemd/system/agentbox.service"
        binary.parent.mkdir(parents=True)
        binary.write_bytes(b"existing")
        with self.assertRaisesRegex(ValueError, "unmanaged"):
            install.deploy(self.root, self.meta, self.files, switch=True)
        self.assertEqual(binary.read_bytes(), b"existing")
        self.assertFalse(self.current.exists())
        self.assertFalse(self.config.exists())

    def test_require_real_directories(self):
        (self.root / "other").mkdir()
        (self.root / "usr").symlink_to("other")
        with self.assertRaises(ValueError):
            install.deploy(self.root, self.meta, self.files)
        self.assertFalse(list((self.root / "other").iterdir()))

    def test_refuse_non_private_installation_tree(self):
        (self.root / "usr/local").mkdir(parents=True)
        (self.root / "usr/local").chmod(0o777)
        with self.assertRaisesRegex(ValueError, "unmanaged directory"):
            install.deploy(self.root, self.meta, self.files)
        self.assertFalse(self.current.exists())

    def test_daemon_does_not_depend_on_local_bin_permissions(self):
        shared = self.root / "usr/local/bin"
        shared.mkdir(parents=True)
        shared.chmod(0o777)
        install.deploy(self.root, self.meta, self.files)
        self.assertFalse(list(shared.iterdir()))
        self.assertEqual(shared.stat().st_mode & 0o777, 0o777)
        unit = (ROOT / "deploy/agentbox.service").read_text()
        self.assertNotIn("/usr/local/bin", unit)
        self.assertIn(f"/{install.CURRENT}/agentboxd serve", unit)
        self.assertIn("Environment=PATH=/usr/sbin:/usr/bin:/sbin:/bin", unit)
        self.assertEqual(
            (self.root / "etc/systemd/system/agentbox.service").resolve(),
            (self.current / "deploy/agentbox.service").resolve(),
        )

    def test_documented_tools_exist_after_installation(self):
        install.deploy(self.root, self.meta, self.files)
        for doc in ("deploy/INSTALL.md", "docs/guide.md"):
            paths = set(re.findall(r"/[\w./-]*agentbox/current/[\w./-]+", (ROOT / doc).read_text()))
            self.assertIn(f"/{install.CURRENT}/agentboxd", paths)
            for path in paths:
                with self.subTest(doc=doc, path=path):
                    self.assertTrue((self.root / path.lstrip("/")).is_file())

    def test_image_pin_and_package_checksum(self):
        bundle = self.root / "bundle"
        image = self.root / "guest"
        image.mkdir()
        (image / "kernel").write_bytes(b"kernel")
        (image / "initrd.gz").write_bytes(b"init")

        def sha(data):
            return hashlib.sha256(data).hexdigest()

        expected = "sha256:" + sha(f"{sha(b'kernel')}:{sha(b'init')}".encode())
        (image / "digest").write_text(expected + "\n")
        self.meta.update(image_digest=expected, daemon_sha256=sha(b"agentboxd"))
        self.files["release.json"] = json.dumps(self.meta).encode()
        sums = []
        for name in install.FILES:
            path = bundle / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(self.files[name])
            sums.append(f"{sha(self.files[name])}  {name}")
        (bundle / "SHA256SUMS").write_text("\n".join(sums) + "\n")
        release, files = install.payload(bundle, image)
        self.assertEqual(release, self.meta)
        self.assertIn(expected.encode(), files["guest.env"])
        (image / "initrd.gz").write_bytes(b"changed")
        with self.assertRaisesRegex(ValueError, "guest"):
            install.payload(bundle, image)
        (bundle / "agentboxd").write_bytes(b"other build")
        with self.assertRaisesRegex(ValueError, "checksum"):
            install.payload(bundle, image)


if __name__ == "__main__":
    unittest.main()
