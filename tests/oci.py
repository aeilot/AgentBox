"""Boot an actual two-layer OCI application built from the pinned Alpine cache."""

import asyncio
import io
import json
import ssl
import subprocess
import sys
import tarfile
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

from harness import ROOT, Host, options
from lifecycle import project
from test_oci import layout
from tls_fixtures import issue

sys.path.insert(0, str(ROOT / "tools"))
from build_guest import fetch  # noqa: E402
from oci_layout import MANIFEST  # noqa: E402


def mirror(args, source, manifest):
    """Exercise the packaged CLI against a TLS registry with no external services."""
    root = source.parent
    dest = root / "downloaded"
    issue(root)
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(root / "gateway.pem", root / "gateway.key")
    resources = {
        f"/v2/demo/app/{'manifests' if item.name == manifest[7:] else 'blobs'}/sha256:{item.name}": item
        for item in (source / "blobs/sha256").iterdir()
    }
    seen = []

    class Mirror(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            data = resources[self.path].read_bytes()
            media = MANIFEST if "/manifests/" in self.path else "application/octet-stream"
            assert self.headers["Accept"] == media and "Authorization" not in self.headers
            seen.append(self.path)
            self.send_response(200)
            self.send_header("Content-Type", media)
            self.send_header("Docker-Content-Digest", self.path.split("/")[-1])
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    with HTTPServer(("127.0.0.1", 0), Mirror) as server:
        server.socket = tls.wrap_socket(server.socket, server_side=True)
        thread = threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True)
        thread.start()
        try:
            command = [
                sys.executable,
                "-I",
                ROOT / "tools/fetch_oci.py",
                "--registry",
                f"https://127.0.0.1:{server.server_port}",
                "--repository",
                "demo/app",
                "--manifest",
                manifest,
                "--arch",
                args.arch,
                "--output",
                dest,
            ]
            untrusted = subprocess.run(command, timeout=10, capture_output=True)
            assert untrusted.returncode and not dest.exists() and not seen, untrusted
            output = subprocess.check_output(
                [*command, "--ca-file", root / "ca.pem"], text=True, timeout=20
            )
            assert output.strip() == manifest and sorted(seen) == sorted(resources)
        finally:
            server.shutdown()
            thread.join()
    return dest


def build(args, host):
    lock = json.loads((ROOT / "guest/packages.lock.json").read_text())
    binaries = []
    for pkg, checksum in lock[args.arch].items():
        if not pkg.startswith(("busybox-", "musl-")):
            continue
        data = fetch(
            ROOT / ".build/downloads" / args.arch,
            lock["release"],
            args.arch,
            pkg,
            checksum,
            offline=True,
        )
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
            for item in tar:
                if item.isfile() and (
                    item.name == "bin/busybox" or item.name.startswith("lib/ld-musl-")
                ):
                    binaries.append((item.name, tar.extractfile(item).read()))
    assert len(binaries) == 2
    root = host.root / "layout"
    manifest = layout(root, arch=args.arch, binaries=binaries)
    root = mirror(args, root, manifest)
    dest = host.root / "built-image"
    image = subprocess.check_output(
        [
            sys.executable,
            "-I",
            ROOT / "tools/build_guest.py",
            "--arch",
            args.arch,
            "--output",
            dest,
            "--offline",
            "--oci-layout",
            root,
            "--oci-manifest",
            manifest,
        ],
        text=True,
    ).strip()
    assert image != host.digest
    path = host.root / "catalog.json"
    path.write_text(
        json.dumps(
            [
                dict(
                    image_dir=str(dest),
                    image_digest=image,
                    vcpus=1,
                    guest_memory_mib=512,
                    slot_memory_mib=768,
                )
            ]
        )
    )
    host.args.extend(["--profiles-file", path])
    return image


async def exercise(host, image, args):
    group = await project(host, "app", allow=False)
    async with group.lease("run", image=image) as agent:
        default = await agent.run_application()
        assert default.code == 0 and default.stdout == b"default:verified:/workspace\n", default
        override = await agent.run_application(
            ['echo "$FLAVOR"; /bin/busybox id -u'], env={"FLAVOR": "changed"}
        )
        assert override.code == 0 and override.stdout == b"changed\n65534\n", override
        assert (await agent.run(["cat", "result"])).stdout == b"default\n"
        assert (await agent.run(["sh", "-c", 'test -z "$FLAVOR"'])).code == 0
    await group.delete()
    result = await asyncio.to_thread(
        subprocess.run,
        [
            sys.executable,
            "-m",
            "agentbox",
            "run",
            *(["--allow-dev"] if args.dev else []),
            "--image",
            image,
            "--application",
            "--env",
            "FLAVOR=cli",
        ],
        env=host.env("app"),
        capture_output=True,
        timeout=80,
    )
    assert result.returncode == 0 and result.stdout == b"cli:verified:/workspace\n", result
    host.verify_history(host.inspect(), empty=True)
    print("PASS  HTTPS mirror, offline OCI build, entrypoint, Cmd, uid, workspace, CLI and cleanup")


if __name__ == "__main__":
    args = options()
    host = Host(args, slots=1, pool=False)
    image = build(args, host)
    with host:
        asyncio.run(exercise(host, image, args))
