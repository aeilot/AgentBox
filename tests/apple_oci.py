"""Build the offline BoxLite baseline from the same Python packages as AgentBox."""

import gzip
import hashlib
import io
import json
import stat
import sys
import tarfile
from pathlib import Path

sys.path.insert(0, "tools")
from build_guest import base_guest, cache_stdlib

fs, _ = base_guest("aarch64", Path(".build/downloads/aarch64"), offline=True)
cache_stdlib(fs)
out = Path(".build/boxlite-bench/oci")
blobs = out / "blobs/sha256"
blobs.mkdir(parents=True, exist_ok=True)


def descriptor(content, media_type):
    sha = hashlib.sha256(content).hexdigest()
    (blobs / sha).write_bytes(content)
    return {"mediaType": media_type, "digest": f"sha256:{sha}", "size": len(content)}


def encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


buffer = io.BytesIO()
with tarfile.open(fileobj=buffer, mode="w") as tar:
    for name, (mode, data) in sorted(fs.entries.items()):
        info = tarfile.TarInfo(name)
        info.mode = stat.S_IMODE(mode)
        if name == "workspace":
            info.uid = info.gid = 65534
        if name == "tmp":
            info.mode = 0o1777
        if stat.S_ISDIR(mode):
            info.type = tarfile.DIRTYPE
            tar.addfile(info)
        elif stat.S_ISLNK(mode):
            info.type = tarfile.SYMTYPE
            info.linkname = data.decode()
            tar.addfile(info)
        else:
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
raw_layer = buffer.getvalue()
prefix = "application/vnd.oci.image."
layer = descriptor(gzip.compress(raw_layer, mtime=0), prefix + "layer.v1.tar+gzip")
platform = {"os": "linux", "architecture": "arm64"}
config = descriptor(
    encode(
        {
            **platform,
            "config": {
                "Env": ["PATH=/usr/bin:/bin"],
                "WorkingDir": "/workspace",
                "User": "65534:65534",
                "Cmd": ["/bin/sleep", "3600"],
            },
            "rootfs": {
                "type": "layers",
                "diff_ids": ["sha256:" + hashlib.sha256(raw_layer).hexdigest()],
            },
        }
    ),
    prefix + "config.v1+json",
)
manifest = descriptor(
    encode(
        {
            "schemaVersion": 2,
            "mediaType": prefix + "manifest.v1+json",
            "config": config,
            "layers": [layer],
        }
    ),
    prefix + "manifest.v1+json",
)
(out / "index.json").write_bytes(
    encode({"schemaVersion": 2, "manifests": [{**manifest, "platform": platform}]})
)
(out / "oci-layout").write_bytes(encode({"imageLayoutVersion": "1.0.0"}))
print(manifest["digest"])
