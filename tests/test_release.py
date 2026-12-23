"""Small fixture archives exercise the release gate without a cross compiler or KVM."""

import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import tomllib
import unittest
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import package_release as package  # noqa: E402
import verify_release as release  # noqa: E402

VERSION = tomllib.loads((ROOT / "Cargo.toml").read_text())["package"]["version"]
COMMIT = "a" * 40


class InstallationDocs(unittest.TestCase):
    def test_release_versions(self):
        python = tomllib.loads((ROOT / "sdk/python/pyproject.toml").read_text())
        node = json.loads((ROOT / "sdk/node/package.json").read_text())
        self.assertEqual(python["project"]["version"], VERSION)
        self.assertEqual(node["version"], VERSION)
        self.assertIn(
            f'__version__ = "{VERSION}"', (ROOT / "sdk/python/agentbox/__init__.py").read_text()
        )
        self.assertIn(
            f"agentbox_runtime-{VERSION}-py3-none-any.whl", (ROOT / "README.md").read_text()
        )
        self.assertIn(f"agentbox-runtime-{VERSION}.tgz", (ROOT / "sdk/node/README.md").read_text())

    @unittest.skipUnless(shutil.which("sha256sum"), "requires sha256sum")
    def test_check_downloaded_assets_before_install(self):
        # Only exercise the verification block, never install packages or start a service.
        code = (ROOT / "deploy/INSTALL.md").read_text().split("```sh\n", 1)[1].split("```", 1)[0]
        script, end, _ = code.partition("python3 -m venv")
        self.assertTrue(end)
        host = f"agentbox-{VERSION}-linux-{os.uname().machine}.tar.gz"
        wheel = f"agentbox_runtime-{VERSION}-py3-none-any.whl"
        node = f"agentbox-runtime-{VERSION}.tgz"
        files = {host: b"host", wheel: b"python", node: b"node"}
        with tempfile.TemporaryDirectory() as work:
            folder = Path(work)

            def check(sums, expected):
                (folder / "SHA256SUMS").write_bytes(sums)
                result = subprocess.run(
                    ["sh", "-c", script], cwd=folder, capture_output=True, timeout=5
                )
                self.assertEqual(result.returncode == 0, expected, result.stderr)

            for name in (host, wheel):
                (folder / name).write_bytes(files[name])
            complete = package.manifest(files)
            check(complete, True)
            check(package.manifest({host: files[host]}), False)
            check(complete + package.manifest({host: files[host]}), False)
            (folder / node).write_bytes(b"changed")
            check(complete, False)
            (folder / node).write_bytes(files[node])
            check(complete, True)
            (folder / host).write_bytes(b"changed")
            check(complete, False)


class Release(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        self.sums = self.folder / "SHA256SUMS"
        self.client = self.folder / f"agentbox_runtime-{VERSION}-py3-none-any.whl"
        self.make_wheel()
        self.make_node()
        for arch in release.MACHINES:
            self.make_host(arch)

    def make_host(self, arch, commit=COMMIT, machine=None):
        files = {path: (ROOT / path).read_bytes() for path in package.PAYLOAD}
        machine = machine or release.MACHINES[arch]
        binary = b"\x7fELF\x02\x01" + bytes(12) + machine.to_bytes(2, "little")
        files["agentboxd"] = binary
        target = f"{arch}-unknown-linux-musl"
        files["release.json"] = package.encode(
            {
                "version": VERSION,
                "arch": arch,
                "commit": commit,
                "target": target,
                "image_digest": json.loads(files["guest/digests.json"])[arch],
                "daemon_sha256": package.sha256(binary),
            }
        )
        files["licenses/rust/COPYRIGHT-library.html"] = b"fixture"
        files["licenses/crates/test/LICENSE"] = b"fixture"
        files["licenses/cargo.json"] = package.encode(
            {
                "target": target,
                "packages": [{"name": "test", "notices": ["licenses/crates/test/LICENSE"]}],
            }
        )
        with contextlib.redirect_stdout(io.StringIO()):
            package.archive(files, self.folder, f"agentbox-{VERSION}-linux-{arch}", 0)

    def make_node(self, change=b""):
        with tarfile.open(self.folder / f"agentbox-runtime-{VERSION}.tgz", "w:gz") as out:
            for path in release.NODE_FILES:
                member = tarfile.TarInfo("package/" + path)
                data = (ROOT / "sdk/node" / path).read_bytes() + change
                member.size = len(data)
                out.addfile(member, io.BytesIO(data))

    def test_refuse_another_node_package_with_the_same_version(self):
        self.make_node(b" ")
        with self.assertRaisesRegex(ValueError, "Node file"):
            release.verify(self.folder, VERSION, COMMIT, write=True)
        self.assertFalse(self.sums.exists())

    def make_wheel(self, change=b""):
        info = f"agentbox_runtime-{VERSION}.dist-info/"
        with zipfile.ZipFile(self.client, "w") as out:
            for path in (ROOT / "sdk/python/agentbox").glob("*.py"):
                out.writestr(f"agentbox/{path.name}", path.read_bytes() + change)
            out.write(ROOT / "LICENSE", info + "licenses/LICENSE")
            out.writestr(
                info + "METADATA",
                f"Name: agentbox-runtime\nVersion: {VERSION}\nLicense-Expression: MIT\n"
                "Provides-Extra: pydantic-ai\n"
                'Requires-Dist: pydantic-ai-slim<3,>=2.84; extra == "pydantic-ai"\n'
                'Requires-Dist: anyio<5,>=4.0; extra == "pydantic-ai"\n',
            )
            out.writestr(
                info + "entry_points.txt", "[console_scripts]\nagentbox = agentbox.cli:main\n"
            )
            for name in ("RECORD", "WHEEL", "top_level.txt"):
                out.writestr(info + name, "")

    def test_round_trip_and_changed_download(self):
        built = release.verify(self.folder, VERSION, COMMIT, write=True)
        self.assertEqual(built, release.verify(self.folder, VERSION, COMMIT, write=False))
        self.assertEqual(len(self.sums.read_text().splitlines()), 4)
        with self.assertRaises(ValueError):
            release.verify(self.folder, VERSION, COMMIT, write=True)
        self.client.write_bytes(b"truncated")
        with self.assertRaisesRegex(ValueError, "checksums"):
            release.verify(self.folder, VERSION, COMMIT, write=False)

    def test_pool_reports_must_match_both_archived_binaries(self):
        with tempfile.TemporaryDirectory() as temp:
            evidence = Path(temp)

            def check():
                release.verify(self.folder, VERSION, COMMIT, write=True, evidence=evidence)

            # Synthetic package identities over the sample counters, for verifier tests only.
            for arch in release.MACHINES:
                name = f"agentbox-{VERSION}-linux-{arch}"
                with tarfile.open(self.folder / f"{name}.tar.gz") as archive:
                    meta = json.load(archive.extractfile(f"{name}/release.json"))
                for strategy in ("replace", "snapshot"):
                    fixture = ROOT / "tests/fixtures" / f"ci45-{strategy}.jsonl"
                    events = [json.loads(line) for line in fixture.read_text().splitlines()]
                    for event in (events[0], events[-1]):
                        event["environment"].update(
                            arch=arch,
                            runtime_version=VERSION,
                            image=meta["image_digest"],
                            daemon_sha256=meta["daemon_sha256"],
                        )
                    file = evidence / f"{arch}-{strategy}.jsonl"
                    file.write_text("".join(json.dumps(row) + "\n" for row in events))
            target = evidence / "aarch64-snapshot.jsonl"
            original = target.read_text()
            target.unlink()
            with self.assertRaisesRegex(ValueError, "missing evidence"):
                check()
            for field, replacement in (
                ("daemon_sha256", "b" * 64),
                ("image", "sha256:" + "0" * 64),
                ("runtime_version", "0.0.0"),
                ("arch", "x86_64"),
            ):
                rows = [json.loads(line) for line in original.splitlines()]
                for row in (rows[0], rows[-1]):
                    row["environment"][field] = replacement
                target.write_text("".join(json.dumps(row) + "\n" for row in rows))
                with (
                    self.subTest(field=field),
                    self.assertRaisesRegex(ValueError, "invalid evidence"),
                ):
                    check()
                self.assertFalse(self.sums.exists())
            target.write_text(original)
            check()
            self.assertTrue(self.sums.exists())

    def test_refuse_mixed_commits_and_wrong_architecture(self):
        self.make_host("aarch64", commit="b" * 40)
        with self.assertRaisesRegex(ValueError, "commit"):
            release.verify(self.folder, VERSION, COMMIT, write=True)
        self.make_host("aarch64", machine=release.MACHINES["x86_64"])
        with self.assertRaisesRegex(ValueError, "ELF"):
            release.verify(self.folder, VERSION, COMMIT, write=True)
        self.assertFalse(self.sums.exists())

    def test_refuse_another_wheel_with_the_same_version(self):
        self.make_wheel(change=b"\n")
        with self.assertRaisesRegex(ValueError, "wheel file"):
            release.verify(self.folder, VERSION, COMMIT, write=True)
        self.assertFalse(self.sums.exists())

    def test_reject_unexpected_release_assets(self):
        (self.folder / "host.log").write_text("diagnostics")
        with self.assertRaisesRegex(ValueError, "file set"):
            release.verify(self.folder, VERSION, COMMIT, write=True)
        self.assertFalse(self.sums.exists())
