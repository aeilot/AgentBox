#!/usr/bin/env python3
"""Fetch one approved platform manifest into a new, validated OCI layout."""

import argparse
import http.client
import json
import os
import re
import runpy
import ssl
import sys
import tarfile
import tempfile
import zlib
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import oci_layout as oci  # noqa: E402

COMPONENT = re.compile(r"[a-z0-9]+(?:(?:\.|__?|-+)[a-z0-9]+)*")


class Registry:
    """One operator-chosen HTTPS origin. No redirects, credentials or tag resolution."""

    def __init__(self, origin, repository, ca_file=None):
        oci.require(
            re.fullmatch(r"https://(?:[a-zA-Z0-9.-]+|\[[0-9a-fA-F:]+\])(?::[0-9]+)?/?", origin),
            "expected an HTTPS registry origin without a path or credentials",
        )
        parts = urlsplit(origin)
        oci.require(parts.hostname and parts.port != 0, "invalid host or port")
        oci.require(
            len(parts.netloc) + 1 + len(repository) <= 255
            and all(COMPONENT.fullmatch(name) for name in repository.split("/")),
            "invalid OCI repository",
        )
        self.host, self.port = parts.hostname, parts.port
        self.root = "/v2/" + repository
        self.context = ssl.create_default_context(cafile=ca_file)
        self.context.minimum_version = ssl.TLSVersion.TLSv1_2

    def get(self, digest, size=None):
        oci.check_digest(digest)
        manifest = size is None
        resource = "manifests" if manifest else "blobs"
        limit = oci.MAX_JSON if manifest else size
        conn = http.client.HTTPSConnection(self.host, self.port, timeout=30, context=self.context)
        try:
            conn.request(
                "GET",
                f"{self.root}/{resource}/{digest}",
                headers={"Accept": oci.MANIFEST if manifest else "application/octet-stream"},
            )
            with conn.getresponse() as response:
                oci.require(response.status == 200, f"registry returned HTTP {response.status}")
                if manifest:
                    oci.require(
                        response.headers.get_content_type() == oci.MANIFEST,
                        "expected a platform manifest",
                    )
                oci.require(
                    response.getheader("Docker-Content-Digest", digest) == digest,
                    "unexpected registry digest",
                )
                oci.require(
                    response.getheader("Content-Encoding", "identity") == "identity"
                    and (response.length is None or 0 < response.length <= limit),
                    "unexpected blob encoding or length",
                )
                data = response.read(limit + 1)
                oci.require(
                    0 < len(data) <= limit
                    and (manifest or len(data) == size)
                    and oci.sha256(data) == digest,
                    "registry content does not match the pinned descriptor",
                )
                return data
        finally:
            conn.close()


def populate(registry, pinned, arch, layout):
    blobs = layout / "blobs" / "sha256"
    blobs.mkdir(parents=True)
    raw = registry.get(pinned)
    (blobs / pinned[7:]).write_bytes(raw)
    config, layers = oci.descriptors(oci.metadata(raw))
    objects = [oci.descriptor(config, {oci.CONFIG})]
    objects.extend(
        oci.descriptor(d, {oci.LAYER, oci.LAYER + "+gzip"}, oci.MAX_BLOB) for d in layers
    )
    oci.require(sum(s for _, s in objects[1:]) <= oci.MAX_TOTAL, "oversized encoded layers")
    for digest, size in objects:
        target = blobs / digest[7:]
        if not target.exists():
            target.write_bytes(registry.get(digest, size))
        if digest == config["digest"]:
            info = oci.metadata(target.read_bytes())
            oci.platform(info, arch)
            oci.process(info.get("config"))
    desc = dict(
        digest=pinned,
        size=len(raw),
        mediaType=oci.MANIFEST,
        platform=dict(os="linux", architecture=oci.PLATFORMS[arch]),
    )
    (layout / "oci-layout").write_bytes(b'{"imageLayoutVersion":"1.0.0"}')
    (layout / "index.json").write_text(json.dumps(dict(schemaVersion=2, manifests=[desc])))
    oci.install(None, layout, pinned, arch)


def fetch(registry, pinned, arch, output):
    oci.check_digest(pinned)
    if not output.name or output.name == ".." or os.path.lexists(output):
        raise FileExistsError("choose a new layout path")
    # Keep downloads private and publish on the same filesystem as the destination.
    rename_new = runpy.run_path(str(ROOT / "sdk/python/agentbox/tree.py"))["rename_new"]
    with tempfile.TemporaryDirectory(prefix=".oci-", dir=output.parent) as tmp:
        layout = Path(tmp) / "item"
        layout.mkdir(mode=0o700)
        populate(registry, pinned, arch, layout)
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        parent = os.open(output.parent, flags)
        try:
            stage = os.open(tmp, flags)
            try:
                rename_new(stage, parent, output.name)
            finally:
                os.close(stage)
        finally:
            os.close(parent)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--registry", required=True, help="HTTPS origin of a trusted read-only mirror")
    p.add_argument("--repository", required=True, help="repository path without a tag or digest")
    p.add_argument("--manifest", required=True, help="approved sha256 platform manifest digest")
    p.add_argument("--arch", choices=oci.PLATFORMS, required=True)
    p.add_argument("--output", type=Path, required=True, help="new path in a private directory")
    p.add_argument("--ca-file", type=Path, help="optional registry CA bundle (PEM)")
    args = p.parse_args()
    try:
        registry = Registry(args.registry, args.repository, args.ca_file)
        fetch(registry, args.manifest, args.arch, args.output)
    except (
        OSError,
        ValueError,
        EOFError,
        tarfile.TarError,
        zlib.error,
        http.client.HTTPException,
    ) as e:
        p.error(str(e))
    print(args.manifest)


if __name__ == "__main__":
    main()
