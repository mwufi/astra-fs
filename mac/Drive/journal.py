"""Durable private copy-on-write pages for a mounted workspace."""

from __future__ import annotations

import contextlib
import errno
import fcntl
import hashlib
import io
import json
import os
import sqlite3
import stat
import uuid
from collections import OrderedDict
from dataclasses import asdict, dataclass, replace
from pathlib import Path

import astra

PAGE = 128 << 10
ZERO = bytes(PAGE)
MAX_RANGES = 256


def private_folder(path: Path):
    try:
        path.mkdir(mode=0o700)
    except FileExistsError:
        pass
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW_ANY", os.O_NOFOLLOW))
    try:
        info = os.fstat(fd)
        if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
            raise PermissionError("Expected an owner-only drive directory")
    finally:
        os.close(fd)
    return path


@dataclass(frozen=True)
class Edit:
    key: str
    path: str
    size: int
    mtime: int
    mode: int
    expected: str | None
    pin: str | None
    source: str | None
    original: int
    keep: int
    version: int = 0
    mode_changed: bool = False
    # The bytes behind pin/source can differ from a rename destination's
    # expected content. Old journals resolve this field from the pinned tree.
    source_content: str | None = None


@dataclass(frozen=True)
class Attempt:
    """Evidence for one frozen generation, independent of later page writes."""

    edit: Edit
    base: str
    message: str
    sha256: str | None = None
    checks: tuple = ()
    commit: str | None = None


def _range_key(edit, ranges):
    # A stale or damaged hint must never omit bytes. Bind it to the exact
    # generation and immutable source, including across app downgrades.
    return hashlib.sha256(astra.encode(
        [edit.key, edit.source_content, edit.original, edit.version, ranges]
    )).digest()


def _ranges(db, edit):
    if not edit.source_content or edit.keep != edit.original or edit.size != edit.original:
        return None
    row = db.execute(
        "SELECT spans,digest FROM write_ranges WHERE file=? "
        "AND length(spans) BETWEEN 1 AND 32768 AND length(digest)=32", (edit.key,)
    ).fetchone()
    if not row:
        return None
    try:
        spans = json.loads(row[0])
        if not isinstance(spans, list) or not 0 < len(spans) <= MAX_RANGES:
            return None
        previous = 0
        for version, first, end in spans:
            if (any(type(i) is not int for i in (version, first, end))
                    or not previous < version <= edit.version or not 0 <= first < end <= edit.size):
                return None
            previous = version
        if row[1] == _range_key(edit, spans):
            return spans
    except (TypeError, ValueError, RecursionError):
        pass
    return None


def _page_ranges(db, edit):
    """Coalesce overlapping writes and split them at the boundaries of cached pages."""
    spans = _ranges(db, edit)
    if not spans:
        return None
    windows = {}
    count = 0
    for first, end in sorted((first, end) for _, first, end in spans):
        while first < end:
            index, start = divmod(first, PAGE)
            stop = min(end - index * PAGE, PAGE)
            page = windows.setdefault(index, [])
            if page and start <= page[-1][1]:
                page[-1] = page[-1][0], max(page[-1][1], stop)
            else:
                count += 1
                if count > MAX_RANGES:
                    return None
                page.append((start, stop))
            first = index * PAGE + stop
    return windows


class Pages:
    """A bounded read-through cache for immutable ranges. One caller per instance."""

    def __init__(self, api, budget=32 << 20):
        self.api = api
        self.limit = max(1, budget // PAGE)
        self.cache = OrderedDict()
        self.received = 0

    def cached(self, pin, path, start):
        return self.cache.get((pin, path, start))

    def part(self, pin, path, size, start, end):
        result = bytearray()
        while start < end:
            first = start - start % PAGE
            key = pin, path, first
            if key not in self.cache:
                # Coalesce adjacent holes only within the actual demand.
                limit = min(size, first + 8 * PAGE, ((end + PAGE - 1) // PAGE) * PAGE)
                for p in range(first + PAGE, limit, PAGE):
                    if (pin, path, p) in self.cache:
                        limit = p
                        break
                out = io.BytesIO()
                self.api.read(pin, path, out, size, first, limit - first)
                data = out.getvalue()
                if len(data) != limit - first or not data:
                    raise OSError(errno.EIO, "Incomplete pinned range")
                self.received += len(data)
                for pos in range(first, limit, PAGE):
                    self.cache[pin, path, pos] = data[pos - first : pos - first + PAGE]
            page = self.cache[key]
            self.cache.move_to_end(key)
            while len(self.cache) > self.limit:
                self.cache.popitem(last=False)
            stop = min(end, first + len(page))
            result += page[start - first : stop - first]
            start = stop
        return bytes(result)


def read_edit(db, pages, edit, offset, length):
    end = min(edit.size, offset + length)
    if end <= offset:
        return b""
    result = bytearray(end - offset)
    pieces = db.execute(
        "SELECT page, body FROM pieces WHERE file = ? AND page BETWEEN ? AND ? ORDER BY page",
        (edit.key, offset // PAGE, (end - 1) // PAGE),
    )

    def original(first, last):
        last = min(last, edit.keep)
        if first < last:
            result[first - offset : last - offset] = pages.part(
                edit.pin, edit.source, edit.original, first, last
            )

    cursor = offset
    for index, body in pieces:
        start = index * PAGE
        original(cursor, start)
        a, b = max(start, offset), min(end, start + len(body))
        if a < b:
            result[a - offset : b - offset] = body[a - start : b - start]
        cursor = start + PAGE
    original(cursor, end)
    return bytes(result)


class Frozen:
    """An independent WAL read transaction. Later local edits can still proceed."""

    def __init__(self, db, pages, edit):
        self.db, self.pages, self.edit = db, pages, edit
        self.offset = 0

    def seek(self, offset):
        self.offset = offset

    def read(self, count):
        data = read_edit(self.db, self.pages, self.edit, self.offset, count)
        self.offset += len(data)
        return data

    def digest(self):
        self.seek(0)
        digest = hashlib.sha256()
        while block := self.read(astra.BLOCK):
            digest.update(block)
        return digest.hexdigest()

    def patch_parts(self):
        # Pages remain the full recovery source of truth. Fall back to them
        # for old journals, size changes and highly fragmented edits.
        windows = _page_ranges(self.db, self.edit)
        for index, data in self.db.execute(
            "SELECT page,body FROM pieces WHERE file=? ORDER BY page", (self.edit.key,)
        ):
            if windows is None:
                yield index * PAGE, data
            else:
                for start, end in windows.pop(index, ()):
                    if end > len(data):
                        raise OSError(errno.EIO, "Incomplete drive journal page")
                    yield index * PAGE + start, data[start:end]
        if windows:
            raise OSError(errno.EIO, "Missing drive journal page")


class Journal:
    def __init__(self, folder):
        self.folder = private_folder(folder)
        self.fd = os.open(folder, os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.path = self.folder / "writes.sqlite"
            for name in ("writes.sqlite", "writes.sqlite-wal", "writes.sqlite-shm", "writes.sqlite-journal"):
                try:
                    info = os.stat(name, dir_fd=self.fd, follow_symlinks=False)
                except FileNotFoundError:
                    continue
                if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                        or info.st_nlink != 1 or info.st_mode & 0o077):
                    raise PermissionError("Unsafe drive journal")
            dbfd = os.open(self.path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
            os.close(dbfd)
            self.db = sqlite3.connect(self.path, check_same_thread=False)
            # New queues return free pages to the OS as edits are acknowledged.
            self.db.execute("PRAGMA auto_vacuum=FULL")
            self.db.execute("PRAGMA journal_mode=WAL")
            self.db.execute("PRAGMA journal_size_limit=1048576")
            self.db.execute("PRAGMA synchronous=FULL")
            self.db.execute("PRAGMA fullfsync=ON")
            self.db.execute("PRAGMA foreign_keys=ON")
            self.db.executescript("""
                CREATE TABLE IF NOT EXISTS edits (
                    file TEXT PRIMARY KEY, path TEXT UNIQUE NOT NULL, metadata TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS pieces (
                    file TEXT REFERENCES edits(file) ON DELETE CASCADE,
                    page INTEGER, body BLOB NOT NULL, PRIMARY KEY(file,page)
                ) WITHOUT ROWID;
                CREATE TABLE IF NOT EXISTS attempts (
                    file TEXT PRIMARY KEY REFERENCES edits(file) ON DELETE CASCADE,
                    evidence TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS write_ranges (
                    file TEXT PRIMARY KEY REFERENCES edits(file) ON DELETE CASCADE,
                    spans BLOB NOT NULL, digest BLOB NOT NULL
                );
                CREATE TABLE IF NOT EXISTS renames (
                    message TEXT PRIMARY KEY, base TEXT NOT NULL, source TEXT NOT NULL,
                    destination TEXT NOT NULL, file TEXT
                );
            """)
        except BaseException:
            os.close(self.fd)
            raise

    def reclaim(self):
        """Trim an empty queue, including older databases without auto-vacuum."""
        if self.db.in_transaction or self.db.execute("SELECT 1 FROM edits LIMIT 1").fetchone():
            return
        # A failed compaction must never turn an acknowledged save into a
        # failure. Leave the queue intact and retry at the next idle point.
        with contextlib.suppress(sqlite3.OperationalError, OSError):
            if self.db.execute("PRAGMA freelist_count").fetchone()[0] > 64:
                self.db.execute("VACUUM")
            self.db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()

    def close(self):
        self.reclaim()
        self.db.close()
        os.close(self.fd)

    def edits(self):
        return [Edit(**json.loads(row[0])) for row in self.db.execute("SELECT metadata FROM edits")]

    def save(self, edit):
        self.db.execute(
            "INSERT INTO edits VALUES (?,?,?) ON CONFLICT(file) DO UPDATE SET "
            "path=excluded.path, metadata=excluded.metadata",
            (edit.key, edit.path, json.dumps(asdict(edit), separators=(",", ":"))),
        )

    def forget(self, edit):
        self.db.execute("DELETE FROM edits WHERE file=?", (edit.key,))

    def advance(self, old, new, *, written=None, first_write=False, accepted=None):
        """Update optional write ranges in the same transaction as their pages."""
        self.save(new)
        if (not new.source_content or new.size != new.keep or new.keep != new.original
                or new.original != old.original):
            return
        # A pre-existing edit without a usable log may already have dirty bytes
        # anywhere in its pages. Only start a log from a clean remote inode.
        spans = [] if first_write else _ranges(self.db, old)
        if spans is None:
            return
        if accepted is not None:
            spans = [row for row in spans if row[0] > accepted]
            if not spans:
                # The acknowledged snapshot now contains every dirty byte.
                # A later chmod or mtime update can publish metadata alone.
                self.db.execute("DELETE FROM pieces WHERE file=?", (old.key,))
        if written is not None:
            spans.append([new.version, *written])
        if not spans or len(spans) > MAX_RANGES:
            self.db.execute("DELETE FROM write_ranges WHERE file=?", (old.key,))
            return
        self.db.execute("INSERT OR REPLACE INTO write_ranges VALUES (?,?,?)",
                        (new.key, astra.encode(spans), _range_key(new, spans)))

    def record(self, attempt):
        self.db.execute("INSERT OR REPLACE INTO attempts VALUES (?,?)",
                        (attempt.edit.key, json.dumps(asdict(attempt), separators=(",", ":"))))

    def attempts(self):
        for key, text in self.db.execute("SELECT file,evidence FROM attempts").fetchall():
            fields = json.loads(text)
            fields["edit"] = Edit(**fields["edit"])
            if fields["edit"].key != key:
                raise OSError(errno.EIO, "Inconsistent publication journal")
            yield Attempt(**fields)

    def clear_attempt(self, key):
        self.db.execute("DELETE FROM attempts WHERE file=?", (key,))

    def record_rename(self, base, source, dest, key):
        args = base, source, dest, key
        existing = self.db.execute(
            "SELECT message FROM renames WHERE base=? AND source=? AND destination=? AND file IS ?",
            args,
        ).fetchone()
        if existing:
            return existing[0]
        message = f"Rename from Astra Drive ({uuid.uuid4().hex})"
        self.db.execute("INSERT INTO renames VALUES (?,?,?,?,?)", (message, *args))
        return message

    def renames(self, pin):
        return {row[0]: row[1:] for row in self.db.execute(
            "SELECT message,base,source,destination,file FROM renames WHERE base<>?", (pin,)
        )}

    def clear_renames(self, pin):
        self.db.execute("DELETE FROM renames WHERE base<>?", (pin,))

    def read(self, pages, edit, offset, length):
        return read_edit(self.db, pages, edit, offset, length)

    @contextlib.contextmanager
    def freeze(self, pages, edit):
        with contextlib.closing(sqlite3.connect(self.path)) as db:
            db.execute("PRAGMA query_only=ON")
            db.execute("BEGIN")
            row = db.execute("SELECT metadata FROM edits WHERE file=?", (edit.key,)).fetchone()
            if row is None or Edit(**json.loads(row[0])) != edit:
                raise OSError(errno.EAGAIN, "The local version changed")
            yield Frozen(db, pages, edit)

    def resize(self, edit, size):
        if size < edit.size:
            first, tail = divmod(size, PAGE)
            self.db.execute("DELETE FROM pieces WHERE file=? AND page>=?", (edit.key, first + bool(tail)))
            if tail:
                self.db.execute(
                    "UPDATE pieces SET body=substr(body,1,?) WHERE file=? AND page=?",
                    (tail, edit.key, first),
                )
        return replace(edit, size=size, keep=min(edit.keep, size))

    def write(self, pages, edit, offset, data):
        self.save(edit)
        end = offset + len(data)
        cursor = offset
        while cursor < end:
            index, within = divmod(cursor, PAGE)
            first = index * PAGE
            stop = min(end, first + PAGE)
            n = stop - cursor
            extent = min(PAGE, max(stop, edit.size) - first)
            if within == 0 and n == extent:
                body = data[cursor - offset : stop - offset]
            else:
                body = bytearray(self.read(pages, edit, first, extent))
                body.extend(ZERO[:extent - len(body)])
                body[within : within + n] = data[cursor - offset : stop - offset]
            self.db.execute("INSERT OR REPLACE INTO pieces VALUES (?,?,?)", (edit.key, index, body))
            cursor = stop
        return replace(edit, size=max(edit.size, end))
