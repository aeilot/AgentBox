"""The offline layout contract. Tests create their own files without a registry."""

import gzip
import io
import json
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import oci_layout as oci  # noqa: E402
from build_guest import Archive  # noqa: E402


def layer(files):
    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode="w") as tar:
        for name, content in files:
            item = tarfile.TarInfo(name)
            item.mode = 0o755
            item.size = len(content)
            tar.addfile(item, io.BytesIO(content))
    return data.getvalue()


def layout(path, *, arch="aarch64", binaries=None, defaults=None, diff=None):
    blobs = path / "blobs" / "sha256"
    blobs.mkdir(parents=True, exist_ok=True)

    def add(media, data):
        if isinstance(data, dict):
            data = json.dumps(data, sort_keys=True).encode()
        digest = oci.sha256(data)
        (blobs / digest[7:]).write_bytes(data)
        return dict(mediaType=media, size=len(data), digest=digest)

    (path / "oci-layout").write_bytes(b'{"imageLayoutVersion":"1.0.0"}')
    first = layer(
        (binaries or [("bin/busybox", b"dummy")])
        + [("version", b"old"), ("obsolete", b"bad"), ("etc/old", b"old")]
    )
    second = layer(
        [
            ("version", b"verified"),
            ("etc/current", b"new"),
            ("etc/.wh..wh..opq", b""),
            (".wh.obsolete", b""),
        ]
    )
    platform = dict(architecture=oci.PLATFORMS[arch], os="linux")
    settings = dict(
        Entrypoint=["/bin/busybox", "sh", "-c"],
        User="65534:65534",
        WorkingDir="/workspace",
        Env=["FLAVOR=default"],
        Cmd=[
            "test ! -f /obsolete && test ! -f /etc/old && "
            "test ! -e /agentbox && test -f /etc/current || exit 17; "
            'read -r version < /version || test -n "$version"; '
            'echo "$FLAVOR:$version:$PWD"; echo "$FLAVOR" > result'
        ],
    )
    settings.update(defaults or {})
    config = add(
        oci.CONFIG,
        platform
        | dict(
            config=settings,
            rootfs=dict(type="layers", diff_ids=[diff or oci.sha256(first), oci.sha256(second)]),
        ),
    )
    m = add(
        oci.MANIFEST,
        dict(
            schemaVersion=2,
            mediaType=oci.MANIFEST,
            config=config,
            layers=[
                add(oci.LAYER + "+gzip", gzip.compress(first, mtime=0)),
                add(oci.LAYER, second),
            ],
        ),
    )
    (path / "index.json").write_text(
        json.dumps(
            dict(
                schemaVersion=2,
                manifests=[
                    dict(
                        digest="sha256:" + "a" * 64, platform=dict(os="linux", architecture="other")
                    ),
                    m | dict(platform=platform),
                ],
            )
        )
    )
    return m["digest"]


class TestLayout(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name)

    def load(self, **options):
        archive = Archive()
        pinned = layout(self.path, **options)
        oci.install(archive, self.path, pinned, "aarch64")
        return archive

    def test_pinned_layers_and_defaults(self):
        fs = self.load()
        self.assertNotIn("agentbox/application/etc/old", fs.entries)
        self.assertNotIn("agentbox/application/obsolete", fs.entries)
        self.assertEqual(fs.entries["agentbox/application/version"][1], b"verified")
        self.assertEqual(fs.entries["agentbox/application/etc/current"][1], b"new")
        self.assertNotIn("bin/busybox", fs.entries)
        self.assertEqual(fs.pack(), self.load().pack())

    def test_reject_unknown_semantics(self):
        for defaults in (
            dict(Volumes={"/data": {}}),
            dict(User="0"),
            dict(WorkingDir="/app"),
            dict(Entrypoint=["/missing"]),
            dict(Env=["FOO=2", "FOO=3"]),
            dict(Cmd="sh"),
            dict(ExposedPorts={"80/tcp": {}}),
        ):
            with self.subTest(defaults=defaults), self.assertRaises(ValueError):
                self.load(defaults=defaults)

    def test_identity_and_platform(self):
        for opts in (
            dict(arch="x86_64"),
            dict(diff="sha256:" + "a" * 64),
            dict(binaries=[("file", b"1"), ("file", b"2")]),
        ):
            with self.subTest(opts=opts), self.assertRaises(ValueError):
                self.load(**opts)
        pinned = layout(self.path)
        manifest = self.path / "blobs" / "sha256" / pinned[7:]
        manifest.write_bytes(b" " * manifest.stat().st_size)
        with self.assertRaisesRegex(ValueError, "digest mismatch"):
            oci.install(Archive(), self.path, pinned, "aarch64")
