"""Registry acquisition keeps the same layout contract as the offline builder."""

import io
import tempfile
import unittest
from email.message import Message
from pathlib import Path
from unittest import mock

from test_oci import layout, oci

# isort: split
import fetch_oci


class RegistryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.source, self.dest = self.root / "source", self.root / "layout"
        self.pinned = layout(self.source)
        self.registry = fetch_oci.Registry("https://mirror.example:443", "demo/new_app-2")
        self.requests = []

    def response(self, digest, size=None):
        data = (self.source / "blobs/sha256" / digest[7:]).read_bytes()
        self.assertTrue(size is None or size == len(data))
        self.requests.append(digest)
        return data

    def fetch(self):
        fetch_oci.fetch(self.registry, self.pinned, "aarch64", self.dest)

    def test_publish_once(self):
        with mock.patch.object(self.registry, "get", side_effect=self.response):
            self.fetch()
            self.assertEqual(len(self.requests), 4)
            self.assertEqual(self.dest.stat().st_mode & 0o777, 0o700)
            with self.assertRaises(FileExistsError):
                self.fetch()
            self.assertEqual(len(self.requests), 4)
            oci.install(None, self.dest, self.pinned, "aarch64")

    def test_no_partial_output(self):
        for opts in (dict(arch="x86_64"), dict(diff="sha256:" + "0" * 64)):
            self.pinned = layout(self.source, **opts)
            with mock.patch.object(self.registry, "get", side_effect=self.response):
                with self.assertRaises(ValueError):
                    self.fetch()
            self.assertEqual(list(self.root.iterdir()), [self.source])

    def test_interrupted_download_removes_staging(self):
        def get(digest, size=None):
            if len(self.requests) == 2:
                raise TimeoutError
            return self.response(digest, size)

        with mock.patch.object(self.registry, "get", side_effect=get):
            with self.assertRaises(TimeoutError):
                self.fetch()
        self.assertEqual(list(self.root.iterdir()), [self.source])

    def test_concurrent_owner_keeps_destination(self):
        def racing_get(digest, size=None):
            self.dest.mkdir(exist_ok=True)
            return self.response(digest, size)

        with mock.patch.object(self.registry, "get", side_effect=racing_get):
            with self.assertRaises(FileExistsError):
                self.fetch()
        self.assertEqual(list(self.dest.iterdir()), [])
        self.assertEqual(set(self.root.iterdir()), {self.source, self.dest})

    def test_origin_and_reference(self):
        for origin, repo in [
            ("http://example.org", "app"),
            ("https://user@example.org", "app"),
            ("https://example.org/path", "app"),
            ("https://example.org", "app:latest"),
            ("https://example.org", "../app"),
            ("https://example.org", "empty//name"),
        ]:
            with self.subTest(origin=origin, repo=repo), self.assertRaises(ValueError):
                fetch_oci.Registry(origin, repo)
        with mock.patch("http.client.HTTPSConnection") as factory:
            self.pinned = "latest"
            with self.assertRaises(ValueError):
                self.fetch()
            factory.assert_not_called()

    def test_http_and_content_validation(self):
        correct = self.response(self.pinned, None)
        for status, data, media, header in [
            (302, correct, oci.MANIFEST, self.pinned),
            (401, correct, oci.MANIFEST, self.pinned),
            (200, correct, oci.MANIFEST, "different"),
            (200, correct, "application/json", self.pinned),
            (200, correct + b" ", oci.MANIFEST, self.pinned),
            (200, bytes(oci.MAX_JSON + 1), oci.MANIFEST, self.pinned),
        ]:
            with (
                self.subTest(status=status, media=media),
                mock.patch("http.client.HTTPSConnection") as factory,
            ):
                conn = factory.return_value
                res = conn.getresponse.return_value.__enter__.return_value
                res.headers = Message()
                res.headers["Content-Type"] = media
                res.headers["Docker-Content-Digest"] = header
                res.getheader.side_effect = res.headers.get
                res.length = None
                res.read.side_effect = io.BytesIO(data).read
                res.status = status
                with self.assertRaises(ValueError):
                    self.fetch()
                self.assertEqual(list(self.root.iterdir()), [self.source])
                conn.request.assert_called_once()
                conn.close.assert_called_once()
