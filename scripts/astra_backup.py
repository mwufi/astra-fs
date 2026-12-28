#!/usr/bin/env python3
"""Back up every current branch of a trusted Astra store and restore it offline."""

from __future__ import annotations

import argparse
import contextlib
import ctypes
import json
import os
import re
import sqlite3
import stat
import subprocess
import sys
import tempfile
import zlib
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from reference.driftfs.cache import check_id, digest
from reference.driftfs.layout import MAX_PAGE, MAX_SIZE, encode, key
from reference.driftfs.repo import Repo
from reference.driftfs.snapshot import Snapshot
from reference.driftfs.store import Conflict, LocalStore, Missing, S3Store
from scripts.astra_auth import valid_branch
from store.s3_bridge import execute

MAX_BRANCHES = 100_000
MAX_METADATA = 128 << 20
MAX_MANIFEST = 32 << 20


class Failure(Exception):
    """Fixed non-sensitive diagnostics only."""


class Local(LocalStore):
    """Reject an oversized local object before allowing the codec to buffer it."""

    def get(self, key, offset=0, length=None):
        limit = (
            64
            if key.startswith("refs/")
            else MAX_SIZE
            if key.startswith("packs/")
            else MAX_METADATA
        )
        try:
            info = (self.root / key).lstat()
        except FileNotFoundError:
            raise Missing(key) from None
        if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
            raise Failure("invalid local store object")
        return super().get(key, offset, info.st_size - offset if length is None else length)


def heads(repo):
    store = repo.io.store
    if isinstance(store, S3Store):
        names = execute(store, "list", "refs", "", "", b"").decode("ascii").splitlines()
    else:
        refs = store.root / "refs"
        if not stat.S_ISDIR(refs.lstat().st_mode):
            raise Failure("expected a branch directory")
        names = []
        with os.scandir(refs) as entries:
            for entry in entries:
                if valid_branch(entry.name):
                    if not entry.is_file(follow_symlinks=False) or len(names) >= MAX_BRANCHES:
                        raise Failure("invalid or oversized branch directory")
                    names.append(entry.name)
    if len(names) != len(set(names)):
        raise Conflict()
    try:
        return {name: repo.head(name)[0] for name in sorted(names)}
    except Missing:
        raise Conflict() from None


class Walk:
    """Read through to a fresh local store during the codec's full verification.

    The verifier pulls one pack at a time from origin(). The SQLite work list
    keeps the history and deduplication index off the Python heap.
    """

    workers = 1

    def __init__(self, source, destination, db):
        self.source = source
        self.destination = destination
        self.db = db
        self.db.executescript("""
            PRAGMA cache_size = -4096;
            CREATE TABLE objects(kind TEXT, id TEXT, size INTEGER, PRIMARY KEY(kind,id)) WITHOUT ROWID;
            CREATE INDEX pending ON objects(id) WHERE size IS NULL;
        """)

    def origin(self, kind, h):
        check_id(h)
        row = self.db.execute(
            "SELECT size FROM objects WHERE kind=? AND id=?", (kind, h)
        ).fetchone()
        if row is None or row[0] is None:
            data = self.source.origin(kind, h)
            if self.destination:
                self.destination.io.put(key(kind, h), data)
                del data
                data = self.destination.origin(kind, h)
            self.db.execute("INSERT OR REPLACE INTO objects VALUES (?, ?, ?)", (kind, h, len(data)))
        else:
            # A shared object costs one source GET. Verify every locator locally.
            data = (self.destination or self.source).origin(kind, h)
        if kind == "pages":
            # Snapshot.verify retains one decoded index. Cap its total expansion
            # before adding another page, even for very compressible metadata.
            size = len(zlib.decompressobj().decompress(data, min(MAX_PAGE, self.remaining) + 1))
            self.remaining -= size
            if self.remaining < 0:
                raise Failure("snapshot metadata exceeds the backup reader limit")
        return data

    def enqueue(self, commits):
        self.db.executemany(
            "INSERT OR IGNORE INTO objects(kind,id) VALUES ('commits',?)",
            ((check_id(h),) for h in commits),
        )

    def run(self, pins):
        self.enqueue(pins.values())
        while row := self.db.execute(
            "SELECT id FROM objects WHERE size IS NULL LIMIT 1"
        ).fetchone():
            current = row[0]
            descriptor = json.loads(self.origin("commits", current))
            parents = descriptor["parents"]
            if (
                not isinstance(parents, list)
                or len(parents) > 2
                or type(descriptor["v"]) is not int
                or type(descriptor["time_ns"]) is not int
                or not isinstance(descriptor["message"], str)
                or not re.fullmatch("[a-f0-9]{32}", descriptor["nonce"])
            ):
                raise Failure("invalid commit metadata")
            self.enqueue(parents)
            self.remaining = MAX_METADATA
            Snapshot(self, current, descriptor).verify()
            del descriptor
        counts = dict.fromkeys(("commits", "pages", "packs"), 0)
        counts.update(self.db.execute("SELECT kind, COUNT(*) FROM objects GROUP BY kind"))
        total = self.db.execute("SELECT SUM(size) FROM objects").fetchone()[0]
        return counts, total


def native_audit(binary, root, pins, counts):
    # Use Blood only on a local copy. In particular never pass AWS credentials,
    # bridge settings, a cache directory or the controller's normal environment.
    output = subprocess.run(
        [str(binary.resolve(strict=True)), "--store", str(root), "audit", "--inventory"],
        env={"PATH": os.defpath},
        cwd=root,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        check=True,
    ).stdout
    report = json.loads(output)
    if (
        pins != {item["branch"]: item["id"] for item in report["heads"]}
        or report["reachable"] != counts
        or any(report["unreferenced"].values())
    ):
        raise Failure("native audit disagrees with the verified history")


def local_path(name):
    if not name or "://" in name:
        raise Failure("expected a local path")
    path = Path(name).expanduser()
    if not path.name or path.name in (".", "..") or path.is_symlink():
        raise Failure("expected a local directory without a final symlink")
    return path.parent.resolve(strict=True) / path.name


def sync(path):
    fd = os.open(path, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def install(source, destination):
    # POSIX rename alone can overwrite a concurrently created empty directory.
    libc = ctypes.CDLL(None, use_errno=True)
    src, dst = os.fsencode(source), os.fsencode(destination)
    if sys.platform == "darwin":
        result = libc.renamex_np(src, dst, 0x4)  # RENAME_EXCL
    elif sys.platform == "linux" and hasattr(libc, "renameat2"):
        result = libc.renameat2(-100, src, -100, dst, 1)  # AT_FDCWD, RENAME_NOREPLACE
    else:
        raise Failure("exclusive directory publication unavailable on this platform")
    if result:
        raise Failure("cannot publish to a fresh destination")
    try:
        sync(destination.parent)
    except OSError:
        raise Failure(
            "directory published but parent sync failed, inspect before retrying"
        ) from None


def manifest(root, pins, expected):
    path = root / "manifest.json"
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_MANIFEST:
        raise Failure("invalid backup manifest")
    with path.open("rb") as stream:
        raw = stream.read(MAX_MANIFEST + 1)
    if digest(raw) != expected or raw != encode({"v": 1, "heads": pins}):
        raise Failure("backup manifest, trusted digest or branch set does not match")


def run(args):
    creating = args.action == "create"
    source_dir = destination = None
    if args.action != "verify":
        destination = local_path(args.destination)
        if os.path.lexists(destination):
            raise Failure("destination already exists")
    if creating and args.store.startswith("s3://"):
        source = Repo(args.store, workers=1)
    else:
        source_dir = local_path(args.store if creating else args.backup)
        root = source_dir if creating else source_dir / "store"
        if not stat.S_ISDIR(root.lstat().st_mode):
            raise Failure("invalid source directory")
        if destination and any(p.samefile(source_dir) for p in destination.parents):
            raise Failure("keep the destination outside the source")
        source = Repo(Local(root), workers=1)

    pins = heads(source)
    if not pins:
        raise Failure("no branches to back up")
    raw = encode({"v": 1, "heads": pins})
    if not creating:
        manifest(source_dir, pins, args.expect)
    parent = destination.parent if destination else None
    with tempfile.TemporaryDirectory(dir=parent, prefix=".astra-backup-") as tmp:
        scratch = Path(tmp)
        stage = scratch / "ready"
        target = None
        if destination:
            stage.mkdir(mode=0o700)
            target = Repo(Local(stage / "store" if creating else stage), workers=1)
        # The codec uses a worker thread for page and pack reads. With a single
        # worker it hands control back to this loop before the next DB access.
        with contextlib.closing(
            sqlite3.connect(scratch / "walk.db", check_same_thread=False)
        ) as db:
            counts, size = Walk(source, target, db).run(pins)
        if target:
            for name, pin in pins.items():
                target.fork(pin, name)
            if heads(target) != pins:
                raise Failure("destination branches do not match")
        if args.bin:
            native_audit(args.bin, (target or source).io.store.root, pins, counts)
        if heads(source) != pins:
            raise Conflict()
        if creating:
            with (stage / "manifest.json").open("xb") as stream:
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
        else:
            manifest(source_dir, pins, args.expect)
        if destination:
            sync(stage)
            install(stage, destination)
    return {
        "action": args.action,
        "branches": len(pins),
        **counts,
        "object_bytes": size,
        "manifest_sha256": digest(raw),
        "native_audit": bool(args.bin),
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    modes = parser.add_subparsers(dest="action", required=True)
    for action in ("create", "verify", "restore"):
        sub = modes.add_parser(action, allow_abbrev=False)
        if action == "create":
            sub.add_argument("--store", required=True, help="local directory or s3://bucket/prefix")
        else:
            sub.add_argument("backup", help="local backup directory")
            sub.add_argument("--expect", required=True, help="trusted manifest SHA-256 from create")
        if action != "verify":
            sub.add_argument("destination", help="fresh local directory in an existing parent")
        sub.add_argument("--bin", type=Path, help="also audit the local store with trusted Blood")
    args = parser.parse_args(argv)
    old = os.umask(0o077)
    try:
        print(json.dumps(run(args), sort_keys=True))
    except Conflict:
        print("astra-backup: branch set changed or local ref name collision", file=sys.stderr)
        return 3
    except Failure as exc:
        print(f"astra-backup: {exc}", file=sys.stderr)
        return 1
    except Exception:  # noqa: BLE001 - SDK failures can contain private URLs or object names.
        print(
            "astra-backup: check source, storage access, free space and integrity", file=sys.stderr
        )
        return 1
    finally:
        os.umask(old)
    return 0


if __name__ == "__main__":
    sys.exit(main())
