"""Durable private copy-on-write extents for a mounted workspace."""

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
from dataclasses import dataclass, replace
from pathlib import Path

import astra

PAGE = 128 << 10
# Bound the cost of splitting a previously written extent. Each extent lies
# within one aligned block, so an indexed lookup never needs a full file scan.
EXTENT = 16 << 10
MERGE_LIMIT = 4 << 10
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
    # An old client must reject a sparse edit instead of ignoring its bytes.
    # Missing fields identify legacy full pages, upgraded on first mutation.
    sparse: bool = False
    truncate_version: int = 0
    # Generation of the last explicit timestamp. Data writes restore the
    # default storage time, while a later chmod keeps the original request.
    mtime_version: int = 0
    # The binding checked on restart can be newer than the pinned source of
    # clean bytes, e.g. after a local rename over another draft.
    expected_pin: str | None = None


@dataclass(frozen=True)
class Attempt:
    """Evidence for one frozen generation, independent of later page writes."""

    edit: Edit
    base: str
    message: str
    sha256: str | None = None
    checks: tuple = ()
    commit: str | None = None
    atomic_metadata: bool = False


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

    @dataclass(frozen=True)
    class _Probe:
        start: int
        data: bytes

    def __init__(self, api, budget=32 << 20, *, small_ranges=False):
        self.api = api
        self.limit = max(1, budget // PAGE)
        self.cache = OrderedDict()
        self.received = 0
        self.small_ranges = small_ranges
        self._dense = None

    def cached(self, pin, path, start):
        # Patch generation requires a complete page starting at this offset.
        page = self.cache.get((pin, path, start))
        return page if isinstance(page, bytes) else None

    def _fetch(self, pin, path, size, start, end, read=None):
        out = io.BytesIO()
        if read is None:
            read = self.api.read
        read(pin, path, out, size, start, end - start)
        data = out.getvalue()
        if len(data) != end - start or not data:
            raise OSError(errno.EIO, "Incomplete pinned range")
        self.received += len(data)
        return data

    def part(self, pin, path, size, start, end, *, read=None):
        """A custom reader may drop the caller's cache lock for immutable I/O only."""
        if not 0 <= start <= end <= size:
            raise OSError(errno.EINVAL, "Invalid pinned range")
        # A scattered seek gets one small verified range. A second miss in
        # the page promotes it. Keep the first page for scans from byte zero.
        # Full-page hits favor a full next miss. A probe takes one LRU slot.
        if self.small_ranges and size > PAGE and start and 0 < end - start <= PAGE // 8:
            first = start - start % PAGE
            if end <= first + PAGE:
                key = pin, path, first
                page = self.cache.get(key)
                if page is None:
                    dense, self._dense = self._dense, None
                    if dense != (pin, path):
                        data = self._fetch(pin, path, size, start, end, read)
                        # A full page may have arrived while this probe was in flight.
                        self.cache.setdefault(key, self._Probe(start, data))
                        if len(self.cache) > self.limit:
                            self.cache.popitem(last=False)
                        return data
                elif isinstance(page, bytes):
                    self._dense = pin, path
                    self.cache.move_to_end(key)
                    return page[start - first : end - first]
                elif page.start <= start and end <= page.start + len(page.data):
                    self.cache.move_to_end(key)
                    return page.data[start - page.start : end - page.start]
                else:
                    self._dense = pin, path

        result = bytearray()
        while start < end:
            first = start - start % PAGE
            key = pin, path, first
            if self.cached(pin, path, first) is None:
                # Coalesce adjacent holes only within the actual demand.
                limit = min(size, first + min(8, self.limit) * PAGE,
                            ((end + PAGE - 1) // PAGE) * PAGE)
                for p in range(first + PAGE, limit, PAGE):
                    if self.cached(pin, path, p) is not None:
                        limit = p
                        break
                # Complete a sequential prefix without retransmitting it.
                # For a probe in the middle, prefer one contiguous request.
                prior = self.cache.get(key)
                data = prior.data if isinstance(prior, self._Probe) and prior.start == first else b""
                if first + len(data) < limit:
                    data += self._fetch(pin, path, size, first + len(data), limit, read)
                for pos in range(first, limit, PAGE):
                    self.cache[pin, path, pos] = data[pos - first : pos - first + PAGE]
                    self.cache.move_to_end((pin, path, pos))
            page = self.cache[key]
            self.cache.move_to_end(key)
            while len(self.cache) > self.limit:
                self.cache.popitem(last=False)
            stop = min(end, first + len(page))
            result += page[start - first : stop - first]
            start = stop
        return bytes(result)


def _pieces(db, edit, offset, end):
    if not edit.sparse:
        return db.execute(
            "SELECT page * ?, body FROM pieces WHERE file=? AND page BETWEEN ? AND ? ORDER BY page",
            (PAGE, edit.key, offset // PAGE, (end - 1) // PAGE),
        )
    return db.execute(
        "SELECT start, body FROM extents WHERE file=? AND start>=? AND start<? ORDER BY start",
        (edit.key, offset - offset % EXTENT, end),
    )


def _extent_rows(key, version, offset, data):
    end = offset + len(data)
    start = offset
    while start < end:
        stop = min(end, start - start % EXTENT + EXTENT)
        yield key, start, version, data[start - offset:stop - offset]
        start = stop


def read_edit(db, pages, edit, offset, length):
    end = min(edit.size, offset + length)
    if end <= offset:
        return b""
    result = bytearray(end - offset)

    def original(first, last):
        last = min(last, edit.keep)
        if first < last:
            result[first - offset : last - offset] = pages.part(
                edit.pin, edit.source, edit.original, first, last
            )

    cursor = offset
    for start, body in _pieces(db, edit, offset, end):
        original(cursor, start)
        a, b = max(start, offset), min(end, start + len(body))
        if a < b:
            result[a - offset : b - offset] = body[a - start : b - start]
        cursor = max(cursor, start + len(body))
    original(cursor, end)
    return bytes(result)


class Frozen:
    """An independent WAL read transaction. Later local edits can still proceed."""

    def __init__(self, db, pages, edit):
        self.db, self.pages, self.edit = db, pages, edit
        self.offset = 0
        self._hashed = None

    def seek(self, offset):
        self.offset = offset

    def read(self, count):
        if self._hashed is not None and count > 0:
            data = self._hashed[self.offset:self.offset + count]
        else:
            data = read_edit(self.db, self.pages, self.edit, self.offset, count)
        self.offset += len(data)
        if self.offset >= self.edit.size:
            self._hashed = None
        return data

    def digest(self):
        self.seek(0)
        if self.edit.size <= astra.BLOCK:
            # The upload will immediately seek back into this same snapshot.
            # Reuse the immutable bytes of a single block until the last read.
            self._hashed = self.read(self.edit.size)
            return hashlib.sha256(self._hashed).hexdigest()
        digest = hashlib.sha256()
        while block := self.read(astra.BLOCK):
            digest.update(block)
        return digest.hexdigest()

    def has_data(self):
        table = "extents" if self.edit.sparse else "pieces"
        return self.db.execute(f"SELECT 1 FROM {table} WHERE file=? LIMIT 1", (self.edit.key,)).fetchone()

    def patch_parts(self):
        if not self.edit.sparse:
            yield from self._legacy_parts()
            return
        # Batch in offset order before applying the gateway's part limit.
        # Edge trimming compares against one cached page at a time.
        run = bytearray()
        first = 0
        for start, data in _pieces(self.db, self.edit, 0, self.edit.size):
            if run and (start != first + len(run) or start % PAGE == 0):
                yield first, bytes(run)
                run.clear()
            if not run:
                first = start
            run.extend(data)
        if run:
            yield first, bytes(run)

    def _legacy_parts(self):
        # Old range hints are optional. Their complete pages remain authoritative.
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
        self.db = None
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
            # Smaller SQLite pages limit WAL traffic for metadata and short
            # updates. Existing WAL databases retain their original page size.
            self.db.execute("PRAGMA page_size=1024")
            self.db.execute("PRAGMA auto_vacuum=FULL")
            self.db.execute("PRAGMA journal_mode=WAL")
            # Keep the checkpoint interval near SQLite's usual 4 MiB.
            page_size = self.db.execute("PRAGMA page_size").fetchone()[0]
            self.db.execute(f"PRAGMA wal_autocheckpoint={(4 << 20) // page_size}")
            self.db.execute("PRAGMA journal_size_limit=1048576")
            self.db.execute("PRAGMA synchronous=FULL")
            self.db.execute("PRAGMA fullfsync=ON")
            self.db.execute("PRAGMA foreign_keys=ON")
            # Initialize a new queue in one FULL commit, including upgrades
            # that add more than one missing table to an existing queue.
            self.db.executescript("""
                BEGIN IMMEDIATE;
                CREATE TABLE IF NOT EXISTS edits (
                    file TEXT PRIMARY KEY, path TEXT UNIQUE NOT NULL, metadata TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS pieces (
                    file TEXT REFERENCES edits(file) ON DELETE CASCADE,
                    page INTEGER, body BLOB NOT NULL, PRIMARY KEY(file,page)
                ) WITHOUT ROWID;
                CREATE TABLE IF NOT EXISTS extents (
                    file TEXT NOT NULL REFERENCES edits(file) ON DELETE CASCADE,
                    start INTEGER NOT NULL, version INTEGER NOT NULL, body BLOB NOT NULL,
                    PRIMARY KEY(file,start)
                );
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
                COMMIT;
            """)
        except BaseException:
            try:
                if self.db is not None:
                    self.db.close()
            finally:
                os.close(self.fd)
            raise

    def reclaim(self):
        """Trim an empty queue, including older databases without auto-vacuum."""
        # A failed idle check or compaction must never turn an acknowledged
        # save into a failure. Retry at the next idle point.
        with contextlib.suppress(sqlite3.OperationalError, OSError):
            if self.db.in_transaction or self.db.execute("SELECT 1 FROM edits LIMIT 1").fetchone():
                return
            if self.db.execute("PRAGMA freelist_count").fetchone()[0] > 64:
                self.db.execute("VACUUM")
            self.db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()

    def close(self):
        with contextlib.ExitStack() as cleanup:
            cleanup.callback(os.close, self.fd)
            cleanup.callback(self.db.close)
            self.reclaim()

    def edits(self):
        return [Edit(**json.loads(row[0])) for row in self.db.execute("SELECT metadata FROM edits")]

    def save(self, edit):
        metadata = json.dumps(vars(edit), separators=(",", ":"))
        # Avoid rewriting the unique path index for every data write.
        if self.db.execute("UPDATE edits SET metadata=? WHERE file=? AND path=?",
                           (metadata, edit.key, edit.path)).rowcount:
            return
        self.db.execute(
            "INSERT INTO edits VALUES (?,?,?) ON CONFLICT(file) DO UPDATE SET "
            "path=excluded.path, metadata=excluded.metadata", (edit.key, edit.path, metadata),
        )

    def forget(self, edit):
        self.db.execute("DELETE FROM edits WHERE file=?", (edit.key,))

    def rebase(self, current, accepted, updated):
        """Only retire bytes now supplied by the acknowledged immutable pin."""
        if current.sparse:
            # A truncate followed by a regrow may have punched a hole in the
            # published bytes. Never import the old suffix into that hole.
            if current.truncate_version <= accepted.version:
                updated = replace(updated, keep=accepted.size)
            self.db.execute(
                "DELETE FROM extents WHERE file=? AND version<=? AND start+length(body)<=?",
                (current.key, accepted.version, updated.keep),
            )
        elif current.version == accepted.version:
            self.db.execute("DELETE FROM pieces WHERE file=?", (current.key,))
            updated = replace(updated, keep=accepted.size)
        self.save(updated)

    @staticmethod
    def _evidence(attempt):
        # JSON encodes tuples directly. Avoid recursively copying every
        # patch check twice, once before sending and once with the receipt.
        fields = {**vars(attempt), "edit": vars(attempt.edit)}
        if not attempt.atomic_metadata:
            del fields["atomic_metadata"]  # Keep existing journal records byte-compatible.
        return json.dumps(fields, separators=(",", ":"))

    def recorded(self, attempt):
        return not self.db.in_transaction and self.db.execute(
            "SELECT 1 FROM attempts WHERE file=? AND evidence=?",
            (attempt.edit.key, self._evidence(attempt)),
        ).fetchone() is not None

    def record(self, attempt):
        self.db.execute("INSERT INTO attempts VALUES (?,?) ON CONFLICT(file) DO UPDATE "
                        "SET evidence=excluded.evidence",
                        (attempt.edit.key, self._evidence(attempt)))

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

    def _upgrade(self, edit, keep):
        if edit.sparse:
            return edit
        # No migration on open. Preserve even the bytes outside a legacy hint.
        # Stream one page at a time within the caller's FULL transaction.
        for page, body in self.db.execute(
            "SELECT page,body FROM pieces WHERE file=? AND page<?",
            (edit.key, (keep + PAGE - 1) // PAGE),
        ):
            self._insert(edit.key, edit.version, page * PAGE, body[:keep - page * PAGE])
        self.db.execute("DELETE FROM pieces WHERE file=?", (edit.key,))
        self.db.execute("DELETE FROM write_ranges WHERE file=?", (edit.key,))
        return replace(edit, sparse=True, truncate_version=edit.version)

    def resize(self, edit, size):
        if size < edit.size:
            edit = self._upgrade(edit, size)
            self.db.execute("DELETE FROM extents WHERE file=? AND start>=?", (edit.key, size))
            if size % EXTENT:
                self.db.execute(
                    "UPDATE extents SET body=substr(body,1,?-start) "
                    "WHERE file=? AND start>=? AND start+length(body)>?",
                    (size, edit.key, size - size % EXTENT, size),
                )
            edit = replace(edit, truncate_version=edit.version + 1)
        return replace(edit, size=size, keep=min(edit.keep, size))

    def _insert(self, key, version, offset, data):
        self.db.executemany("INSERT INTO extents VALUES (?,?,?,?)",
                            _extent_rows(key, version, offset, data))

    def _neighbor(self, key, offset, *, adjacent=False):
        if offset % EXTENT == 0:
            return None
        return self.db.execute(
            "SELECT start,version,body FROM extents WHERE file=? AND start BETWEEN ? AND ? "
            "ORDER BY start DESC LIMIT 1", (key, offset - offset % EXTENT, offset if adjacent else offset - 1),
        ).fetchone()

    def write(self, edit, offset, data, *, uploading):
        return self.write_batch(edit, ((offset, data),), uploading=uploading)

    def write_batch(self, edit, runs, *, uploading):
        """Commit sorted, disjoint runs in the caller's single FULL transaction."""
        runs = tuple(runs)
        end = -1
        for offset, data in runs:
            if offset <= end or not data:
                raise ValueError("Expected nonempty, separated write runs")
            end = offset + len(data)
        if not runs:
            return edit
        edit = self._upgrade(edit, edit.size)
        # Keep every run's generation, but encode and index the final inode
        # only once. No intermediate version is visible outside this commit.
        final = replace(edit, size=max(edit.size, end), version=edit.version + len(runs), mtime_version=0)
        self.save(final)
        # With no previous extents these runs cannot overlap any dirty bytes.
        # A pinned source needs no reads, splits, or per-run range deletes.
        first, body = runs[0]
        append = first > edit.size or (first == edit.size and len(body) >= MERGE_LIMIT)
        if append or (len(runs) > 1 and not self.db.execute(
            "SELECT 1 FROM extents WHERE file=? LIMIT 1", (edit.key,)
        ).fetchone()):
            self.db.executemany("INSERT INTO extents VALUES (?,?,?,?)", (
                row for version, (offset, data) in enumerate(runs, edit.version + 1)
                for row in _extent_rows(edit.key, version, offset, data)
            ))
        else:
            for version, (offset, data) in enumerate(runs, edit.version + 1):
                self._overwrite(edit.key, version, offset, data, uploading=uploading)
        return final

    def _overwrite(self, key, version, offset, data, *, uploading):
        """Replace exactly the dirty bytes. Never read the immutable file to write it."""
        end = offset + len(data)
        # Only the two edge rows may have surviving bytes. Pack small runs
        # in either direction, keeping generations separate across a live
        # snapshot or uncertain receipt so its ACK retires only its own bytes.
        merge = (len(data) < MERGE_LIMIT and not uploading and
                 not self.db.execute("SELECT 1 FROM attempts WHERE file=?", (key,)).fetchone())
        left = self._neighbor(key, offset)
        right = self._neighbor(key, end, adjacent=merge)
        self.db.execute("DELETE FROM extents WHERE file=? AND start>=? AND start<?",
                        (key, offset, end))
        if left:
            pos, _, body = left
            prefix = body[:offset - pos]
            if merge and pos + len(body) >= offset and end - pos <= MERGE_LIMIT:
                self.db.execute("DELETE FROM extents WHERE file=? AND start=?", (key, pos))
                offset, data = pos, prefix + data
            elif len(prefix) < len(body):
                self.db.execute("UPDATE extents SET body=? WHERE file=? AND start=?",
                                (prefix, key, pos))
        if right:
            pos, previous, body = right
            suffix = body[end - pos:]
            if suffix and merge and len(data) + len(suffix) <= MERGE_LIMIT:
                if pos == end:
                    self.db.execute("DELETE FROM extents WHERE file=? AND start=?", (key, pos))
                data = bytes(data) + suffix
            elif suffix and pos < end:
                self.db.execute("INSERT INTO extents VALUES (?,?,?,?)",
                                (key, end, previous, suffix))
        self._insert(key, version, offset, data)
