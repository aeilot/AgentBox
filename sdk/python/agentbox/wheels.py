"""Install a pinned set of pure Python wheels inside one private guest."""

from __future__ import annotations

import asyncio
import hashlib
import os
import re
import stat
import tempfile
from collections.abc import Mapping
from pathlib import Path
from uuid import uuid4

from . import tree
from .transport import AgentBoxError

_WHEEL = re.compile(
    r"([A-Za-z0-9][A-Za-z0-9_.]*)-([0-9][A-Za-z0-9._+]*)-(?:py2\.py3|py3)-none-any\.whl"
)
_SPEC = re.compile(r"([A-Za-z0-9][A-Za-z0-9_.-]*)(?:==([0-9][A-Za-z0-9._+]*))?")

# Run solely as the guest tenant. Keep the installer out of the interpreter
# startup path. Only a successful install can become the user site directory.
_INSTALL = """
import os, runpy, shutil, site, sys
from pathlib import Path

root=Path(sys.argv[1])
site_dir=Path(site.getusersitepackages())
stage=root / "site"
try:
    if os.path.lexists(site_dir):
        raise SystemExit(73)
    sys.path.insert(0,str(root/sys.argv[2]))
    os.environ["PIP_CONFIG_FILE"]=os.devnull
    sys.argv=["pip","--isolated","--disable-pip-version-check","--no-cache-dir","--no-input",
              "install","--no-index","--no-deps","--no-compile","--only-binary=:all:",
              "--require-hashes","--find-links",str(root),"--target",str(stage),
              "-r",str(root/"requirements.txt")]
    try:
        runpy.run_module("pip",run_name="__main__")
    except SystemExit as exit:
        if exit.code:
            raise
    site_dir.parent.mkdir(parents=True, exist_ok=True)
    if os.path.lexists(site_dir):
        raise SystemExit(73)
    stage.rename(site_dir)
finally:
    shutil.rmtree(root,ignore_errors=True)
"""


def _canonical(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _read(parent: int, name: str, digest: str, remaining: int) -> bytes:
    flags = os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(name, flags, dir_fd=parent), "rb") as file:
        info = os.fstat(file.fileno())
        if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= min(tree.MAX_FILE, remaining):
            raise ValueError("expected a bounded regular wheel")
        data = file.read(info.st_size + 1)
    if len(data) != info.st_size or hashlib.sha256(data).hexdigest() != digest:
        raise ValueError("wheel checksum mismatch")
    return data


class Wheelhouse:
    """A local, caller-approved wheel set. No package is imported on the host."""

    def __init__(self, directory: str | Path, pins: Mapping[str, str]):
        self._directory = Path(directory)
        self._files = {}
        for name, digest in pins.items():
            parsed = _WHEEL.fullmatch(name)
            if not parsed or len(name) > 255 or not re.fullmatch(r"[a-f0-9]{64}", digest):
                raise ValueError("expected a pure Python wheel name and lowercase SHA-256")
            package = _canonical(parsed[1])
            if package in self._files:
                raise ValueError("one pinned version per package is required")
            self._files[package] = (name, parsed[2], digest)
        if "pip" not in self._files:
            raise ValueError("include a pinned pip wheel")

    def _pack(self, packages: tuple[str, ...]) -> bytes:
        if not 1 <= len(packages) <= 128:
            raise ValueError("expected 1 to 128 explicit package names")
        lines = []
        selected = {"pip": self._files["pip"]}
        for spec in packages:
            match = _SPEC.fullmatch(spec)
            if match is None:
                raise ValueError("expected a package name or exact version")
            key = _canonical(match[1])
            if key not in self._files or key in selected:
                raise ValueError("package absent from lock or requested twice")
            name, version, digest = self._files[key]
            if match[2] is not None and match[2] != version:
                raise ValueError("requested version differs from the lock")
            selected[key] = name, version, digest
            lines.append(f"{key}=={version} --hash=sha256:{digest}\n")
        # A new directory includes only selected, verified wheel bytes. No
        # other path beneath the application's wheelhouse leaves the client.
        with tempfile.TemporaryDirectory() as temp:
            staging = Path(temp)
            (staging / "requirements.txt").write_text("".join(lines), encoding="ascii")
            remaining = tree.MAX_BYTES
            parent = os.open(self._directory, tree.DIR)
            try:
                for name, _, digest in selected.values():
                    data = _read(parent, name, digest, remaining)
                    (staging / name).write_bytes(data)
                    remaining -= len(data)
            finally:
                os.close(parent)
            return tree.pack(staging, root="wheels")

    async def install(self, agent, *packages: str) -> str:
        """Install one complete bundle. List each transitive dependency explicitly."""
        if agent.sharing != "exclusive":
            raise AgentBoxError("IsolationUnavailable", "wheel installation needs exclusive use")
        data = await asyncio.to_thread(self._pack, packages)
        path = "/workspace/.agentbox-wheels-" + uuid4().hex
        await agent._tree("checkout", path, data)
        result = await agent.run(
            ["/usr/bin/python3", "-IBS", "-c", _INSTALL, path, self._files["pip"][0]], timeout_s=120
        )
        if result.code == 73:
            raise AgentBoxError("Conflict", "Python user site already exists")
        if result.code:
            raise AgentBoxError(
                "InstallationFailed", "guest pip did not install the selected bundle"
            )
        return (result.stdout + result.stderr).decode(errors="replace")
