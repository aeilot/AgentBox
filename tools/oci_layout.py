"""Read a pinned, offline OCI application layout into a separate Guest root.

This accepts a deliberately narrow subset. The builder never extracts a tar to
the host, executes a layer, inherits registry credentials or resolves a URL.
"""

import gzip
import hashlib
import io
import json
import os
import re
import stat
import tarfile
from pathlib import PurePosixPath

OCI = "application/vnd.oci.image."
MANIFEST = OCI + "manifest.v1+json"
CONFIG = OCI + "config.v1+json"
LAYER = OCI + "layer.v1.tar"
PLATFORMS = {"x86_64": "amd64", "aarch64": "arm64"}
MAX_BLOB = 64 << 20
MAX_JSON = 1 << 20
MAX_TOTAL = 128 << 20
MAX_ENTRIES = 16384
ROOT = "agentbox/application"


def require(ok, message):
    if not ok:
        raise ValueError(message)


def _unique(items):
    result = {}
    for k, value in items:
        require(k not in result, "duplicate OCI JSON field")
        result[k] = value
    return result


def metadata(raw):
    require(len(raw) <= MAX_JSON, "oversized metadata")
    data = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique)
    require(isinstance(data, dict), "expected a JSON object")
    return data


def read(root, parts, limit):
    """Only allow regular files below the chosen directory, without links."""
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC
    directory = os.open(root, flags | os.O_DIRECTORY)
    try:
        for name in parts[:-1]:
            child = os.open(name, flags | os.O_DIRECTORY, dir_fd=directory)
            os.close(directory)
            directory = child
        fd = os.open(parts[-1], flags | os.O_NONBLOCK, dir_fd=directory)
        with os.fdopen(fd, "rb") as f:
            info = os.fstat(fd)
            require(stat.S_ISREG(info.st_mode) and info.st_size <= limit, "invalid OCI file")
            data = f.read(limit + 1)
            require(len(data) == info.st_size, "inconsistent OCI file")
            return data
    finally:
        os.close(directory)


def sha256(data):
    return "sha256:" + hashlib.sha256(data).hexdigest()


def check_digest(digest):
    require(
        isinstance(digest, str) and re.fullmatch(r"sha256:[0-9a-f]{64}", digest), "invalid digest"
    )


def descriptor(desc, allowed, limit=MAX_JSON):
    require(isinstance(desc, dict) and desc.get("mediaType") in allowed, "unknown OCI media type")
    require(not any(k in desc for k in ("data", "urls", "artifactType")), "nonlocal descriptor")
    digest, size = desc.get("digest"), desc.get("size")
    check_digest(digest)
    require(type(size) is int and 0 < size <= limit, "invalid blob size")
    return digest, size


def blob(root, desc, allowed, limit=MAX_JSON):
    digest, size = descriptor(desc, allowed, limit)
    data = read(root, ["blobs", "sha256", digest[7:]], size)
    require(len(data) == size and sha256(data) == digest, "blob digest mismatch")
    return data


def platform(info, arch):
    require(
        isinstance(info, dict)
        and info.get("os") == "linux"
        and info.get("architecture") == PLATFORMS[arch],
        "unsupported image platform",
    )
    variant = info.get("variant")
    require(
        variant is None or (arch, variant) in (("aarch64", "v8"), ("x86_64", "v1")),
        "unsupported architecture variant",
    )
    require(
        not info.get("os.features") and not info.get("os.version") and not info.get("features"),
        "platform requirements unavailable",
    )


def process(config):
    require(isinstance(config, dict), "missing image runtime config")
    allowed = {"User", "WorkingDir", "Entrypoint", "Cmd", "Env", "Labels"}
    require(not config.keys() - allowed, "unsupported image defaults or mount requirements")
    require(config.get("User") in ("65534", "65534:65534"), "expected OCI user 65534:65534")
    require(config.get("WorkingDir") == "/workspace", "expected OCI WorkingDir /workspace")
    entry, cmd, pairs = (config.get(k, []) for k in ("Entrypoint", "Cmd", "Env"))
    for args in (entry, cmd, pairs):
        require(
            isinstance(args, list) and all(isinstance(s, str) and "\x00" not in s for s in args),
            "invalid OCI argument vector",
        )
    require(
        entry and entry[0].startswith("/") and 1 <= len(entry) + len(cmd) <= 128,
        "expected an absolute Entrypoint and up to 128 default arguments",
    )
    env = {}
    for pair in pairs:
        key, sep, value = pair.partition("=")
        require(
            sep
            and re.fullmatch(r"[a-zA-Z_][a-zA-Z_0-9]{0,63}", key)
            and key not in env
            and key not in {"HOME", "LANG", "PWD", "OLDPWD"}
            and not key.startswith(("AGENTBOX_", "LC_", "LD_", "DYLD_", "PYTHON")),
            "unsupported image environment",
        )
        env[key] = value
    result = dict(entrypoint=entry, cmd=cmd, env=env)
    require(
        len(env) <= 32 and len(json.dumps(result).encode()) <= 16384, "oversized image defaults"
    )
    return result


def path_of(raw):
    name = PurePosixPath(raw)
    require(
        name.parts
        and not name.is_absolute()
        and ".." not in name.parts
        and len(name.parts) <= 64
        and len(str(name).encode()) <= 1024
        and all(len(p.encode()) <= 255 and "\x00" not in p for p in name.parts),
        "invalid layer path",
    )
    require(
        name.parts[0] not in {"workspace", "proc", "sys", "dev", "tmp", "run"},
        "content under a runtime mount is unsupported",
    )
    return name


def changes(raw, remaining):
    """Collect removals separately so a whiteout only removes lower-layer files."""
    writes, removes, opaque, seen = {}, set(), set(), set()
    with tarfile.open(fileobj=io.BytesIO(raw), mode="r:") as archive:
        for item in archive:
            if item.name in (".", "./", "workspace", "tmp") and item.isdir():
                continue
            name = path_of(item.name)
            require(name not in seen and len(seen) < remaining, "duplicate or excessive entries")
            seen.add(name)
            require(
                item.type in (tarfile.REGTYPE, tarfile.AREGTYPE, tarfile.DIRTYPE)
                and not item.sparse
                and not (item.mode & 0o7000)
                and not any("xattr" in k or "sparse" in k for k in item.pax_headers),
                "only ordinary files and directories are supported",
            )
            require(
                item.uid == item.gid == 0,
                "only root-owned immutable application files are supported",
            )
            require(not any(p.startswith(".wh.") for p in name.parts[:-1]), "invalid whiteout path")
            if name.name.startswith(".wh."):
                require(item.isfile() and item.size == 0, "invalid whiteout")
                if name.name == ".wh..wh..opq":
                    opaque.add(name.parent)
                else:
                    leaf = name.name[4:]
                    require(
                        leaf not in ("", ".", "..") and not leaf.startswith(".wh."), "bad whiteout"
                    )
                    removes.add(name.parent / leaf)
            elif item.isdir():
                require(item.size == 0, "invalid directory data")
                writes[name] = (stat.S_IFDIR | (item.mode & 0o555), b"")
            else:
                require(0 <= item.size <= MAX_BLOB, "oversized layer entry")
                writes[name] = (
                    stat.S_IFREG | (item.mode & 0o555),
                    archive.extractfile(item).read(),
                )
    return writes, removes, opaque, len(seen)


def apply(tree, raw, remaining):
    writes, removes, opaque, count = changes(raw, remaining)
    for name in list(tree):
        if name in removes or any(parent in removes or parent in opaque for parent in name.parents):
            del tree[name]
    for name in sorted(writes):
        mode, data = writes[name]
        if name in tree:
            require(
                stat.S_ISDIR(mode) == stat.S_ISDIR(tree[name][0]),
                "type replacement needs a whiteout",
            )
        for parent in name.parents:
            if parent.parts:
                ancestor = tree.setdefault(parent, (stat.S_IFDIR | 0o555, b""))
                require(stat.S_ISDIR(ancestor[0]), "non-directory layer parent")
        tree[name] = mode, data
        require(len(tree) <= MAX_ENTRIES, "too many image paths")
    return count


def descriptors(manifest):
    layers = manifest.get("layers")
    require(
        manifest.get("schemaVersion") == 2
        and "artifactType" not in manifest
        and "subject" not in manifest
        and manifest.get("mediaType", MANIFEST) == MANIFEST
        and isinstance(layers, list)
        and 1 <= len(layers) <= 32,
        "unsupported OCI manifest",
    )
    return manifest.get("config"), layers


def install(fs, root, pinned, arch):
    """Validate the complete layout, optionally copying it into a guest archive."""
    layout = metadata(read(root, ["oci-layout"], MAX_JSON))
    require(layout == {"imageLayoutVersion": "1.0.0"}, "unsupported OCI layout")
    index = metadata(read(root, ["index.json"], MAX_JSON))
    require(
        index.get("schemaVersion") == 2
        and isinstance(index.get("manifests"), list)
        and index.get("mediaType", OCI + "index.v1+json") == OCI + "index.v1+json",
        "invalid image index",
    )
    selected = [m for m in index["manifests"] if isinstance(m, dict) and m.get("digest") == pinned]
    require(len(selected) == 1, "expected one pinned manifest")
    desc = selected[0]
    platform(desc.get("platform"), arch)
    manifest = metadata(blob(root, desc, {MANIFEST}))
    config_desc, layers = descriptors(manifest)
    config = metadata(blob(root, config_desc, {CONFIG}))
    platform(config, arch)
    defaults = process(config.get("config"))
    rootfs = config.get("rootfs")
    require(
        isinstance(rootfs, dict)
        and rootfs.get("type") == "layers"
        and isinstance(rootfs.get("diff_ids"), list)
        and len(layers) == len(rootfs["diff_ids"]),
        "inconsistent layer list",
    )
    tree = {}
    remaining, entries = MAX_TOTAL, MAX_ENTRIES
    for desc, diff in zip(layers, rootfs["diff_ids"], strict=True):
        raw = blob(root, desc, {LAYER, LAYER + "+gzip"}, MAX_BLOB)
        if desc["mediaType"].endswith("+gzip"):
            with gzip.GzipFile(fileobj=io.BytesIO(raw)) as gz:
                raw = gz.read(remaining + 1)
        remaining -= len(raw)
        require(remaining >= 0 and sha256(raw) == diff, "invalid uncompressed layer or size")
        entries -= apply(tree, raw, entries)
    program = path_of(defaults["entrypoint"][0][1:])
    mode = tree.get(program, (0, None))[0]
    require(stat.S_ISREG(mode) and mode & 0o001, "missing executable Entrypoint")
    if fs is None:
        return
    for name, (mode, data) in tree.items():
        fs.add(f"{ROOT}/{name}", data, mode)
    for name in ("workspace", "tmp"):
        fs.add(f"{ROOT}/{name}", mode=stat.S_IFDIR | 0o755)
    fs.add(
        "agentbox/application.json",
        json.dumps(defaults | {"manifest": pinned}, sort_keys=True, separators=(",", ":")).encode(),
    )
