#!/usr/bin/env python3
"""Save a stopped, empty runtime ledger or restore it to a new paused state directory."""

import argparse
import fcntl
import hashlib
import json
import os
import shutil
import sqlite3
import stat
import tempfile
from contextlib import closing
from pathlib import Path


def require(condition, message):
    if not condition:
        raise ValueError(message)


def private(path, *, directory=False):
    meta = path.lstat()
    kind = stat.S_ISDIR if directory else stat.S_ISREG
    require(kind(meta.st_mode) and meta.st_uid == os.geteuid(), "expected a service-owned path")
    require(meta.st_mode & 0o077 == 0, "expected owner-only permissions")


def sync_directory(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def check(db):
    db.execute("PRAGMA trusted_schema=OFF")
    version = db.execute("PRAGMA user_version").fetchone()[0]
    require(version in (2, 3, 4, 5, 6, 7), "expected AgentBox schema 2 through 7")
    require(db.execute("PRAGMA integrity_check").fetchall() == [("ok",)], "integrity check failed")
    require(db.execute("PRAGMA foreign_key_check").fetchone() is None, "foreign key check failed")
    require(db.execute("SELECT 1 FROM slots LIMIT 1").fetchone() is None, "drain all slots first")
    pending = db.execute(
        "SELECT 1 FROM agents WHERE phase NOT IN ('destroyed','reset_verified') "
        "UNION ALL SELECT 1 FROM requests WHERE admitting=1 AND reply IS NULL "
        "UNION ALL SELECT 1 FROM groups WHERE state='deleting' LIMIT 1"
    ).fetchone()
    require(pending is None, "reconcile pending operations first")
    if version >= 3:
        total = db.execute("SELECT bytes FROM artifact_usage WHERE singleton=1").fetchone()
        actual = db.execute("SELECT coalesce(sum(length(body)),0) FROM artifacts").fetchone()
        require(total == actual, "artifact accounting mismatch")
    if version >= 5:
        require(
            db.execute("SELECT 1 FROM shared_members WHERE closed_ms IS NULL LIMIT 1").fetchone()
            is None,
            "unsettled shared members",
        )
    if version >= 4:
        require(
            db.execute(
                "SELECT 1 FROM workspaces w JOIN groups g ON g.id=w.gid WHERE w.writer IS NOT NULL "
                "OR g.state<>'open' UNION ALL SELECT 1 FROM workspace_images WHERE staged=1 LIMIT 1"
            ).fetchone()
            is None,
            "pending or orphan workspace",
        )
        for image, size, digest in db.execute("SELECT id,bytes,sha256 FROM workspace_images"):
            total, hasher = 0, hashlib.sha256()
            for offset, block in db.execute(
                "SELECT offset,body FROM workspace_chunks WHERE image=? ORDER BY offset", (image,)
            ):
                require(offset == total, "workspace chunk order")
                total += len(block)
                hasher.update(block)
            require(total == size and hasher.hexdigest() == digest, "workspace digest mismatch")
    if version >= 7:
        total = db.execute("SELECT bytes FROM volume_usage WHERE singleton=1").fetchone()
        actual, orphan = db.execute(
            "SELECT coalesce(sum(length(body)),0),count(*) FILTER (WHERE NOT EXISTS("
            "SELECT 1 FROM volume_chunks c WHERE c.gid=b.gid AND c.hash=b.hash)) FROM volume_blocks b"
        ).fetchone()
        require(not orphan and total and actual == total[0], "volume block accounting mismatch")
        for gid, volume, size, digest, state in db.execute(
            "SELECT v.gid,v.id,v.bytes,v.sha256,g.state FROM volumes v JOIN groups g ON v.gid=g.id"
        ):
            require(state == "open", "orphan volume")
            pos, hasher = 0, hashlib.sha256()
            for offset, key, body in db.execute(
                "SELECT offset,c.hash,b.body FROM volume_chunks c JOIN volume_blocks b "
                "ON b.gid=c.gid AND b.hash=c.hash WHERE c.gid=? AND c.volume=? ORDER BY offset",
                (gid, volume),
            ):
                require(
                    offset == pos and len(body) == min(128 << 10, size - pos), "volume chunk order"
                )
                require(hashlib.sha256(body).hexdigest() == key, "volume block digest")
                hasher.update(body)
                pos += len(body)
            require(
                pos == size and (not size or hasher.hexdigest() == digest), "volume digest mismatch"
            )
    return version


def publish(temp, path):
    with temp.open("rb") as source:
        os.fsync(source.fileno())
        digest = hashlib.file_digest(source, "sha256").hexdigest()
    # link is an atomic no-replace operation on the destination filesystem.
    os.link(temp, path)
    sync_directory(path.parent)
    return digest


def save(state, output):
    private(state, directory=True)
    private(output.parent, directory=True)
    book = state / "ledger.sqlite"
    private(book)
    require(not output.resolve().is_relative_to(state.resolve()), "store backups outside state")
    with (state / "writer.lock").open("rb") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError("stop agentboxd before backup") from None
        require(not any((state / "slots").iterdir()), "unreconciled slot directory")
        with tempfile.TemporaryDirectory(dir=output.parent) as workspace:
            temp = Path(workspace) / "ledger.sqlite"
            temp.touch(mode=0o600, exist_ok=False)
            uri = book.resolve().as_uri() + "?mode=ro"
            with (
                closing(sqlite3.connect(uri, uri=True)) as source,
                closing(sqlite3.connect(temp)) as db,
            ):
                source.execute("PRAGMA trusted_schema=OFF")
                source.backup(db)
                db.execute("PRAGMA trusted_schema=OFF")
                require(
                    db.execute("PRAGMA journal_mode=DELETE").fetchone() == ("delete",),
                    "failed to consolidate the backup",
                )
                version = check(db)
            return {"schema": version, "sha256": publish(temp, output)}


def restore(backup, digest, state):
    private(backup)
    # Check a private copy of the bytes. Never replay a WAL next to a saved file.
    with tempfile.TemporaryDirectory(dir=state.parent) as workspace:
        temp = Path(workspace) / "ledger.sqlite"
        with backup.open("rb") as source, temp.open("xb") as target:
            os.fchmod(target.fileno(), 0o600)
            shutil.copyfileobj(source, target)
        with temp.open("rb") as stream:
            require(hashlib.file_digest(stream, "sha256").hexdigest() == digest, "digest mismatch")
        uri = temp.resolve().as_uri() + "?mode=ro&immutable=1"
        with closing(sqlite3.connect(uri, uri=True)) as db:
            version = check(db)
        # Restore into an unused path. Never copy old credentials or active VM state.
        state.mkdir(mode=0o700)
        (state / "pool.paused").touch(mode=0o600, exist_ok=False)
        sync_directory(state)
        copied = publish(temp, state / "ledger.sqlite")
        sync_directory(state.parent)
        return {"schema": version, "sha256": copied, "pool_paused": True}


def main():
    root = argparse.ArgumentParser(description=__doc__)
    commands = root.add_subparsers(dest="action", required=True)
    export = commands.add_parser(
        "save", help="use an offline state and a new file in a private directory"
    )
    export.add_argument("--state-dir", type=Path, required=True)
    export.add_argument("--out", type=Path, required=True)
    recover = commands.add_parser(
        "restore", help="restore into a directory that does not yet exist"
    )
    recover.add_argument("--state-dir", type=Path, required=True)
    recover.add_argument("--backup", type=Path, required=True)
    recover.add_argument("--sha256", required=True)
    args = root.parse_args()
    os.umask(0o077)
    try:
        if args.action == "save":
            result = save(args.state_dir, args.out)
        else:
            result = restore(args.backup, args.sha256, args.state_dir)
    except (OSError, sqlite3.Error, ValueError) as exc:
        root.error(str(exc))
    print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    main()
