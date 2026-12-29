"""Crash-resumable, authenticated, bounded upload staging for one gateway.

Persist bytes before acknowledging their offset. Persist a receipt before
removing the payload. No mutable branch is written outside the store CAS.
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import re
import sqlite3
import sys
import threading
import time
from dataclasses import asdict
from pathlib import Path

from bridges.cloud.origin import Error, Upload
from reference.driftfs.layout import encode

BLOCK = 8 << 20
UPLOAD_ID = re.compile("[a-f0-9]{32}")
TTL = 24 * 3600


def sync_dir(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def private_state(root: Path):
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = root.lstat()
    if root.is_symlink() or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise ValueError("use a private state directory owned by this user (0700)")


class Staging:
    def __init__(self, root, origin, namespace, *, max_file=32 << 30, max_total=64 << 30):
        private_state(root)
        self.root = root / "transfers"
        private_state(self.root)
        self.lock_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        self.db = None
        try:
            fcntl.flock(self.lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.origin = origin
            self.max_file, self.max_total = max_file, max_total
            self.lock = threading.RLock()
            self.busy = set()
            ledger = root / "uploads.db"
            if ledger.is_symlink() or (not ledger.exists() and any(self.root.iterdir())):
                raise ValueError("missing or invalid staging ledger, restore a consistent backup")
            self.db = sqlite3.connect(ledger, check_same_thread=False)
            self.db.row_factory = sqlite3.Row
            self.db.executescript("""
                PRAGMA synchronous = FULL;
                CREATE TABLE IF NOT EXISTS workspace (name TEXT PRIMARY KEY);
                CREATE TABLE IF NOT EXISTS cleanup (id TEXT PRIMARY KEY);
                CREATE TABLE IF NOT EXISTS uploads (
                    id TEXT PRIMARY KEY, owner TEXT, request BLOB,
                    size INTEGER, offset INTEGER, updated INTEGER,
                    attempted INTEGER DEFAULT 0, receipt TEXT);
            """)
            name = hashlib.sha256(namespace.encode()).hexdigest()
            with self.db:
                row = self.db.execute("SELECT name FROM workspace").fetchone()
                if not row:
                    self.db.execute("INSERT INTO workspace VALUES (?)", (name,))
                elif row[0] != name:
                    raise ValueError("state already belongs to a different store")
            self.collect(startup=True)
        except BaseException:
            self.close()
            raise

    def close(self):
        if self.db is not None:
            self.db.close()
        os.close(self.lock_fd)

    def _remove(self, key):
        directory = self.root / key
        if not UPLOAD_ID.fullmatch(key) or directory.is_symlink():
            raise OSError("unexpected staging directory")
        if directory.exists():
            for name in ("apply.json", "data"):
                (directory / name).unlink(missing_ok=True)
            directory.rmdir()
            sync_dir(self.root)

    def _reap(self, key):
        """A transient unlink failure must never turn a receipt into a failed write."""
        with self.lock:
            try:
                self._remove(key)
                with self.db:
                    self.db.execute("DELETE FROM cleanup WHERE id = ?", (key,))
            except (OSError, sqlite3.Error):
                print("staging cleanup deferred", file=sys.stderr)

    def _forget(self, key):
        with self.lock, self.db:
            self.db.execute("INSERT OR IGNORE INTO cleanup VALUES (?)", (key,))
            self.db.execute("DELETE FROM uploads WHERE id = ?", (key,))

    def collect(self, *, startup=False):
        """Commit retirement in SQLite before reclaiming any staged payload."""
        with self.lock:
            if startup:
                known = {
                    r[0]
                    for r in self.db.execute("SELECT id FROM uploads UNION SELECT id FROM cleanup")
                }
                for folder in self.root.iterdir():
                    if folder.is_symlink() or not UPLOAD_ID.fullmatch(folder.name):
                        raise ValueError("unknown item in staging directory")
                    if folder.name not in known:
                        # An interruption during begin() can leave an empty allocation.
                        # Keep nonempty untracked stages for manual recovery.
                        entries = list(folder.iterdir())
                        if entries and (
                            entries != [folder / "data"]
                            or entries[0].is_symlink()
                            or entries[0].stat().st_size
                        ):
                            raise ValueError("untracked staged bytes, restore the matching ledger")
                        self._remove(folder.name)
                    elif self.db.execute(
                        "SELECT 1 FROM uploads WHERE id = ? AND receipt IS NOT NULL", (folder.name,)
                    ).fetchone():
                        with self.db:
                            self.db.execute(
                                "INSERT OR IGNORE INTO cleanup VALUES (?)", (folder.name,)
                            )
            expired = self.db.execute(
                "SELECT id FROM uploads WHERE updated < ?", (int(time.time()) - TTL,)
            ).fetchall()
            for (key,) in expired:
                if key not in self.busy:
                    self._forget(key)
            for (key,) in self.db.execute("SELECT id FROM cleanup").fetchall():
                if key not in self.busy:
                    self._reap(key)

    def _complete(self, key, receipt):
        with self.lock, self.db:
            self.db.execute(
                "UPDATE uploads SET receipt = ?, updated = ? WHERE id = ?",
                (receipt, int(time.time()), key),
            )
            self.db.execute("INSERT OR IGNORE INTO cleanup VALUES (?)", (key,))
        self._reap(key)

    def _update(self, key, **values):
        with self.lock, self.db:
            values["updated"] = int(time.time())
            assignments = ", ".join(f"{name} = ?" for name in values)
            self.db.execute(
                f"UPDATE uploads SET {assignments} WHERE id = ?", (*values.values(), key)
            )

    @contextlib.contextmanager
    def _lease(self, actor, key, *, new=False):
        if not UPLOAD_ID.fullmatch(key):
            raise Error(404, "unknown upload")
        with self.lock:
            record = self.db.execute("SELECT * FROM uploads WHERE id = ?", (key,)).fetchone()
            if record is None and not new or record is not None and record["owner"] != actor.id:
                raise Error(404, "unknown upload")
            spec = None
            if record is not None:
                spec = Upload.parse(json.loads(record["request"]))
                spec.authorize(actor)
            if key in self.busy:
                raise Error(503, "upload busy", **{"Retry-After": "2"})
            self.busy.add(key)
        try:
            yield record, spec
        finally:
            with self.lock:
                self.busy.remove(key)

    @staticmethod
    def _status(spec, key, offset, receipt=None):
        return {"id": key, "offset": offset, "chunk_size": BLOCK, "commit": receipt, **spec.echo()}

    def begin(self, actor, spec):
        spec.authorize(actor)
        if spec.size > self.max_file:
            raise Error(413, "file exceeds the configured upload limit")
        # Preserve old request bytes and upload IDs. New metadata is part of
        # the owner's durable request, including an explicit zero mode/time.
        fields = {name: value for name, value in asdict(spec).items() if value is not None}
        request = encode(fields)
        key = hashlib.sha256(actor.id.encode() + b"\x00" + request).hexdigest()[:32]
        with self._lease(actor, key, new=True) as (record, _):
            if record is not None:
                if record["request"] != request:
                    raise Error(409, "upload identity collision")
                if record["receipt"] is None and not record["attempted"]:
                    self.origin.plan(spec, actor)
                return self._status(spec, key, record["offset"], record["receipt"])
            self.origin.plan(spec, actor)
            with self.lock, self.db:
                count, total = self.db.execute(
                    "SELECT COUNT(*), COALESCE(SUM(size),0) FROM uploads WHERE receipt IS NULL"
                ).fetchone()
                if count >= 256 or spec.size > self.max_total - total:
                    raise Error(507, "staging capacity reserved")
                directory = self.root / key
                if self.db.execute("SELECT 1 FROM cleanup WHERE id = ?", (key,)).fetchone():
                    raise Error(503, "staging cleanup pending", **{"Retry-After": "60"})
                if directory.exists():
                    raise Error(507, "untracked upload allocation")
                directory.mkdir(mode=0o700)
                with (directory / "data").open("xb") as stream:
                    os.fsync(stream.fileno())
                sync_dir(directory)
                sync_dir(self.root)
                self.db.execute(
                    "INSERT INTO uploads (id,owner,request,size,offset,updated) VALUES (?,?,?,?,0,?)",
                    (key, actor.id, request, spec.size, int(time.time())),
                )
            return self._status(spec, key, 0)

    def append(self, actor, key, offset, payload, digest):
        if not 0 < len(payload) <= BLOCK:
            raise Error(400, "invalid block size")
        if hashlib.sha256(payload).hexdigest() != digest:
            raise Error(422, "block SHA-256 mismatch")
        with self._lease(actor, key) as (record, spec):
            if (
                record["receipt"]
                or record["attempted"]
                or offset != record["offset"]
                or offset + len(payload) > record["size"]
            ):
                raise Error(409, "upload offset changed or upload is complete")
            with (self.root / key / "data").open("r+b") as stream:
                if stream.seek(0, os.SEEK_END) < offset:
                    raise OSError("acknowledged upload is truncated")
                # Discard a tail that reached disk before the last DB transaction.
                stream.truncate(offset)
                stream.seek(offset)
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
            offset += len(payload)
            self._update(key, offset=offset)
            return self._status(spec, key, offset)

    def commit(self, actor, key):
        with self._lease(actor, key) as (record, spec):
            if record["receipt"]:
                return self._status(spec, key, record["size"], record["receipt"])
            if record["offset"] != spec.size:
                raise Error(409, "upload incomplete")
            data = self.root / key / "data"
            checksum = hashlib.sha256()
            with data.open("rb") as stream:
                while block := stream.read(1 << 20):
                    checksum.update(block)
            if data.stat().st_size != spec.size or checksum.hexdigest() != spec.sha256:
                if not record["attempted"]:
                    self._update(key, offset=0)
                raise Error(422, "file SHA-256 mismatch")
            receipt = None
            if record["attempted"]:
                receipt = self.origin.recover(spec, key, data)
            if receipt is None:
                self._update(key, attempted=1)
                receipt = self.origin.publish(spec, actor, key, data)
            self._complete(key, receipt)
            return self._status(spec, key, spec.size, receipt)

    def cancel(self, actor, key):
        with self._lease(actor, key) as (record, spec):
            if record["receipt"]:
                raise Error(409, "upload already published")
            if record["attempted"]:
                receipt = self.origin.recover(
                    spec, key, self.root / key / "data", cancelling=True
                )
                if receipt:
                    self._complete(key, receipt)
                    raise Error(409, "upload already published")
            self._forget(key)
            self._reap(key)
        return {"cancelled": True, **spec.echo()}
