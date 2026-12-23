#!/usr/bin/env python3
"""Prepare the pinned, optional DeerFlow test harness without a full gateway installation.

Accept the upstream source archive only in a disposable build directory.
Use the upstream wheel hashes for the import closure on CPython 3.12.
"""

import argparse
import hashlib
import re
import tarfile
import tomllib
from pathlib import Path

PIN = "46748a72e9219a0ea181f5932741837a9da3ba2d"
ARCHIVE = "862e38df3e9a5ad3b9c6d0ec7d17d05e01efbae466ce845bb1cfaefc6c6b320f"
PACKAGES = """alembic annotated-types anyio certifi cffi charset-normalizer cryptography greenlet
h11 httpcore httpx idna jsonpatch jsonpointer langchain-core langchain-protocol langgraph
langgraph-checkpoint langgraph-prebuilt langgraph-sdk langsmith mako markupsafe orjson
ormsgpack packaging pycparser pydantic pydantic-core python-dotenv pyyaml regex requests
requests-toolbelt sqlalchemy tenacity typing-extensions typing-inspection urllib3 uuid-utils
websockets xxhash zstandard""".split()


def requirements(lock):
    lines = []
    for name in PACKAGES:
        (entry,) = (p for p in lock["package"] if p["name"] == name)
        hashes = sorted({w["hash"] for w in entry["wheels"]})
        if not hashes or not all(re.fullmatch("sha256:[0-9a-f]{64}", h) for h in hashes):
            raise ValueError("missing pinned wheel")
        lines.append(
            f"{name}=={entry['version']} " + " ".join("--hash=" + h for h in hashes) + "\n"
        )
    return "".join(lines)


def prepare(source, destination):
    prefix = f"deer-flow-{PIN}/"
    with source.open("rb") as f:
        if hashlib.file_digest(f, "sha256").hexdigest() != ARCHIVE:
            raise ValueError("unexpected DeerFlow source digest")
        f.seek(0)
        with tarfile.open(fileobj=f, mode="r:gz") as bundle:
            destination.mkdir()
            for item in bundle:
                if not item.isfile() or not item.name.startswith(prefix):
                    continue
                path = item.name.removeprefix(prefix)
                if path == "backend/uv.lock":
                    lock = tomllib.loads(bundle.extractfile(item).read().decode())
                    (destination / "requirements.txt").write_text(requirements(lock))
                elif path == "LICENSE":
                    (destination / "LICENSE").write_bytes(bundle.extractfile(item).read())
                elif path.startswith(
                    (
                        "backend/packages/harness/deerflow/",
                        "backend/packages/extension-api/deerflow_extension_api/",
                    )
                ) and path.endswith(".py"):
                    relative = Path(*Path(path).parts[3:])
                    if ".." in relative.parts or relative.is_absolute():
                        raise ValueError("invalid source path")
                    target = destination / relative
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with target.open("xb") as out:
                        out.write(bundle.extractfile(item).read())
    for filename in (
        "deerflow/community/boxlite/box.py",
        "deerflow_extension_api/__init__.py",
        "requirements.txt",
        "LICENSE",
    ):
        if not (destination / filename).is_file():
            raise ValueError("incomplete test harness")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path, help=f"tar.gz from bytedance/deer-flow at {PIN}")
    parser.add_argument("destination", type=Path, help="new directory")
    args = parser.parse_args()
    prepare(args.source, args.destination)
