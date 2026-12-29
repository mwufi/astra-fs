"""Linux write ordering, fault injection and recovery with a real SQLite WAL."""

import errno
import hashlib
import os
import random
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import astra_mount as live
import journal as storage
from journal import MAX_RANGES, PAGE


def connect(folder, original=None):
    api = Mock()
    api.json.return_value = {"branch": "*", "subtree": None, "max_upload": 64 << 20}
    entries = []
    if original is not None:
        entries.append(dict(path="file", kind="file", size=len(original), mtime=1,
                            mode=0o600, content_id="1" * 64))

        def read(pin, path, out, size, offset, length):
            out.write(original[offset:offset + length])

        api.read.side_effect = read
    api.tree.return_value = {"commit": "0" * 64, "entries": entries}
    with patch.object(live.astra.Gateway, "session"):
        return live.Operations(live.FileSystem(api, "main", folder))


class Combining(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name).resolve()

    def mount(self, original=None):
        ops = connect(self.folder, original)
        self.addCleanup(ops.fs.close)
        return ops

    def test_adjacent_overlap_append_and_sparse_reads_across_handles(self):
        ops = self.mount()
        writer = ops.create("/file", 0o600)
        tail = ops.open("/file", os.O_WRONLY | os.O_APPEND)
        reader = ops.open("/file", os.O_RDONLY)
        journal = ops.fs.journal
        with patch.object(journal, "write_batch", wraps=journal.write_batch) as write:
            ops.write(None, b"abcd", PAGE - 2, writer)
            ops.write(None, b"ef", 0, tail)
            ops.write(None, b"XYZ", PAGE - 1, writer)
            ops.write(None, b"!", PAGE, tail, append=False)
            self.assertEqual(ops.getattr("/file")["st_size"], PAGE + 4)
            self.assertEqual(ops.read(None, PAGE, PAGE - 4, reader), b"\0\0aX!Zef")
            self.assertEqual(ops.read(None, 1, PAGE + 4, reader), b"")
            self.assertFalse(write.called)
            ops.fsync(None, 1, reader)
            ops.flush(None, writer)
            ops.flush(None, writer)
            self.assertEqual(write.call_count, 1)
            ops.write(None, b"?", 0, tail)
            ops.release(None, tail)
            self.assertEqual(write.call_count, 2)
        self.assertEqual(ops.read(None, 10, PAGE - 2, reader), b"aX!Zef?")

    def test_admission_limits_and_synchronous_handles(self):
        ops = self.mount()
        h = ops.create("/file", 0o600)
        self.assertEqual(ops.write(None, b"", 1 << 30, h), 0)
        for offset, size, code in [(-1, 1, errno.EINVAL), (0, (1 << 20) + 1, errno.EINVAL),
                                   (ops.fs.limit, 1, errno.EFBIG)]:
            with self.assertRaises(OSError) as failure:
                ops.write(None, bytes(size), offset, h)
            self.assertEqual(failure.exception.errno, code)
        self.assertEqual(ops.getattr(None, h)["st_size"], 0)
        for i in range(MAX_RANGES + 1):
            ops.write(None, b"a", i, h)
        journal = ops.fs.journal
        self.assertEqual(journal.edits()[0].size, MAX_RANGES)
        for p in range(1, 9):
            ops.write(None, b"z", p * PAGE, h)
        # Nine one-byte records fit in memory even across nine pages.
        self.assertEqual(journal.edits()[0].size, MAX_RANGES)
        for flag in (os.O_SYNC, os.O_DSYNC):
            sync = ops.open("/file", os.O_RDWR | flag | os.O_APPEND)
            ops.write(None, b"s", 0, sync)
            self.assertEqual(journal.edits()[0].size, ops.getattr(None, h)["st_size"])
        self.assertEqual(ops.read(None, 3, 8 * PAGE, h), b"zss")

    def test_sparse_multi_page_write_and_offline_sync(self):
        original = b"x" * (4 * PAGE)
        ops = self.mount(original)
        h = ops.open("/file", os.O_RDWR)
        with patch.object(ops.fs.api, "read", side_effect=live.astra.Interrupted("offline")) as read:
            ops.write(None, b"AB", PAGE - 2, h)
            ops.write(None, b"d", 2 * PAGE + 6, h)
            ops.write(None, b"CDE", PAGE - 1, h)
            self.assertEqual(ops.fs.status()["pending"], 1)
            self.assertEqual(ops.read(None, 4, PAGE - 2, h), b"ACDE")
            self.assertFalse(read.called)
            with self.assertRaises(OSError) as failure:
                ops.read(None, 5, PAGE - 3, h)  # Includes one unknown byte.
            self.assertEqual(failure.exception.errno, errno.ENETDOWN)
            ops.fsync(None, 0, h)
            self.assertEqual(ops.read(None, 4, PAGE - 2, h), b"ACDE")
            self.assertEqual(read.call_count, 1)
        ops.fs.close()
        restarted = self.mount(original)
        journal = restarted.fs.journal
        with journal.freeze(restarted.fs.upload_pages, journal.edits()[0]) as snap:
            self.assertEqual(list(snap.patch_parts()),
                             [(PAGE - 2, b"AC"), (PAGE, b"DE"), (2 * PAGE + 6, b"d")])
        h = restarted.open("/file", os.O_RDONLY)
        self.assertEqual(restarted.read(None, 6, PAGE - 3, h), b"xACDEx")

    def test_spread_writes_are_sparse_before_and_after_the_barrier(self):
        ops = self.mount(b"x" * (128 * PAGE))
        h = ops.open("/file", os.O_RDWR)
        journal = ops.fs.journal
        ops.fs.api.read.side_effect = AssertionError("tried fetching old bytes")
        positions = list(range(128))
        random.Random(430).shuffle(positions)
        changes = journal.db.total_changes
        with patch.object(journal, "write_batch", wraps=journal.write_batch) as write:
            for index in positions:
                ops.write(None, bytes([index]) * 4096, index * PAGE + 17, h)
            self.assertFalse(write.called)
            ops.fsync(None, 0, h)
        self.assertEqual(write.call_count, 1)
        self.assertFalse(journal.db.in_transaction)
        self.assertEqual(journal.db.total_changes - changes, 129)  # One inode and 128 extents.
        self.assertEqual(journal.edits()[0].version, 128)
        self.assertEqual(list(journal.db.execute("SELECT version FROM extents ORDER BY start")),
                         [(i + 1,) for i in range(128)])
        with journal.freeze(ops.fs.upload_pages, journal.edits()[0]) as snap:
            self.assertEqual(list(snap.patch_parts()), [
                (i * PAGE + 17, bytes([i]) * 4096) for i in range(128)
            ])
        self.assertEqual(ops.fs.status()["received"], 0)
        for flag in (os.O_SYNC, os.O_DSYNC):
            writer = ops.open("/file", os.O_RDWR | flag)
            self.assertEqual(ops.write(None, b"sync", flag % PAGE, writer), 4)
            self.assertEqual(journal.read(ops.fs.pages, journal.edits()[0], flag % PAGE, 4), b"sync")

    def test_disjoint_overwrites_keep_the_frozen_bytes_and_newer_generations(self):
        ops = self.mount()
        h = ops.create("/file", 0o600)
        journal = ops.fs.journal
        body = b"abcdefgh"
        ops.write(None, body, 0, h)
        ops.fsync(None, 0, h)
        first, = journal.edits()
        with journal.freeze(ops.fs.upload_pages, first) as snap:
            self.assertEqual(snap.digest(), hashlib.sha256(body).hexdigest())
            ops.write(None, b"Z", 6, h)
            ops.write(None, b"XY", 1, h)
            ops.write(None, b"!", 10, h)
            with patch.object(ops.fs, "writing", first.key):
                ops.fsync(None, 0, h)
            # Resume part-way, then restart the transfer. The final read
            # releases the hashed block. A retry still sees the pinned WAL.
            with patch.object(storage, "read_edit", wraps=storage.read_edit) as read:
                snap.seek(2)
                self.assertEqual(snap.read(3), b"cde")
                snap.seek(0)
                self.assertEqual(snap.read(100), body)
                self.assertFalse(read.called)
                snap.seek(0)
                self.assertEqual(snap.read(100), body)
                self.assertEqual(read.call_count, 1)
        self.assertEqual(list(journal.db.execute("SELECT start,version,body FROM extents ORDER BY start")),
                         [(0, 1, b"a"), (1, 2, b"XY"), (3, 1, b"def"),
                          (6, 3, b"Z"), (7, 1, b"h"), (10, 4, b"!")])
        ops.fs.close()
        resumed = self.mount()
        h = resumed.open("/file", os.O_RDONLY)
        self.assertEqual(resumed.read(None, 100, 0, h), b"aXYdefZh\0\0!")

    def test_invalid_batch_order_is_rejected_before_inserting_overlaps(self):
        ops = self.mount()
        ops.create("/file", 0o600)
        journal = ops.fs.journal
        original, = journal.edits()
        for runs in ([(10, b"x"), (0, b"y")], [(2, b"abc"), (4, b"!")], [(0, b"")]):
            with self.assertRaises(ValueError), journal.db:
                journal.write_batch(original, runs, uploading=False)
            self.assertEqual(journal.edits(), [original])
            self.assertIsNone(journal.db.execute("SELECT 1 FROM extents").fetchone())

    def test_payload_bound_rollback_and_caller_mutation(self):
        ops = self.mount()
        h = ops.create("/file", 0o600)
        body = bytearray(b"A" * (1 << 20))
        ops.write(None, body, PAGE - 3, h)
        body[0] = ord("B")
        with patch.object(ops.fs.journal, "write_batch", side_effect=OSError(errno.ENOSPC, "full")):
            with self.assertRaises(OSError) as failure:
                ops.write(None, b"Z", PAGE - 2, h)
            self.assertEqual(failure.exception.errno, errno.ENOSPC)
            self.assertEqual(ops.read(None, 4, PAGE - 3, h), b"AAAA")
        ops.write(None, b"Z", PAGE - 2, h)
        self.assertEqual(ops.fs.journal.edits()[0].size, PAGE - 3 + len(body))
        self.assertEqual(ops.read(None, 4, PAGE - 3, h), b"AZAA")

    def test_sqlite_full_keeps_committed_bytes_and_buffered_retry(self):
        ops = self.mount()
        h = ops.create("/file", 0o600)
        ops.write(None, b"stable", 0, h)
        ops.fsync(None, 0, h)
        journal = ops.fs.journal
        db = journal.db
        original, = journal.edits()
        limit = db.execute("PRAGMA max_page_count").fetchone()[0]
        used = db.execute("PRAGMA page_count").fetchone()[0]
        body = b"x" * (64 << 10)
        # Constrain this disposable database only. The first extent fits,
        # then SQLite must roll back the whole batch with SQLITE_FULL.
        db.execute(f"PRAGMA max_page_count={used + 20}")
        try:
            ops.write(None, body, 0, h)
            for barrier in (lambda: ops.fsync(None, 0, h), lambda: ops.flush(None, h)):
                with self.assertRaises(OSError) as failure:
                    barrier()
                self.assertEqual(failure.exception.errno, errno.ENOSPC)
                self.assertFalse(db.in_transaction)
                self.assertEqual(journal.edits(), [original])
                self.assertEqual(journal.read(ops.fs.pages, original, 0, 6), b"stable")
                self.assertEqual(ops.read(None, len(body), 0, h), body)
        finally:
            db.execute(f"PRAGMA max_page_count={limit}")
        ops.fsync(None, 0, h)
        ops.fs.close()
        fresh = self.mount()
        h = fresh.open("/file", os.O_RDONLY)
        self.assertEqual(fresh.read(None, len(body), 0, h), body)

    def test_dense_overlap_and_random_dirty_subranges(self):
        rng = random.Random(43523)
        original = rng.randbytes(PAGE)
        model = bytearray(original)
        ops = self.mount(original)
        h = ops.open("/file", os.O_RDWR)
        for _ in range(MAX_RANGES):
            offset = rng.randrange(32 << 10)
            data = rng.randbytes(rng.randrange(1, 4096))
            model[offset:offset + len(data)] = data
            ops.write(None, data, offset, h)
            a, b = sorted(rng.sample(range(40 << 10), 2))
            self.assertEqual(ops.read(None, b - a, a, h), model[a:b])
        ops.fsync(None, 0, h)
        self.assertEqual(ops.read(None, PAGE, 0, h), model)

    def test_failed_barriers_keep_all_runs_and_retry_exactly_once(self):
        ops = self.mount()
        h = ops.create("/file", 0o600, os.O_RDWR | os.O_APPEND)
        ops.write(None, b"first", 0, h)
        ops.write(None, b"last", 2 * PAGE, h, append=False)
        journal = ops.fs.journal
        journal.db.execute(f"""
            CREATE TEMP TRIGGER stop BEFORE INSERT ON extents WHEN NEW.start = {2 * PAGE}
            BEGIN SELECT RAISE(ABORT, 'disk full'); END
        """)
        for call in (lambda: ops.fsync(None, 0, h), lambda: ops.flush(None, h),
                     lambda: ops.truncate(None, 1, h)):
            with self.assertRaises(OSError) as failure:
                call()
            self.assertEqual(failure.exception.errno, errno.EIO)
            self.assertEqual(journal.edits()[0].size, 0)
            self.assertIsNone(journal.db.execute("SELECT 1 FROM extents").fetchone())
            self.assertEqual(ops.read(None, 8, 2 * PAGE, h), b"last")
        journal.db.execute("DROP TRIGGER stop")
        ops.write(None, b"!", 0, h)
        ops.flush(None, h)
        self.assertEqual(ops.read(None, 1 << 20, 0, h), b"first".ljust(2 * PAGE, b"\0") + b"last!")

    def test_seeded_edits_against_bytearray(self):
        rng = random.Random(914)
        data = bytearray(rng.randbytes(11 * PAGE))
        ops = self.mount(bytes(data))
        h = ops.open("/file", os.O_RDWR)
        for i in range(160):
            offset = rng.randrange(12 * PAGE)
            if i % 37 == 21:
                ops.truncate(None, offset, h)
                data = data[:offset].ljust(offset, b"\0")
            else:
                block = rng.randbytes(rng.randrange(1, 2 * PAGE))
                ops.write(None, block, offset, h)
                if offset > len(data):
                    data.extend(bytes(offset - len(data)))
                data[offset:offset + len(block)] = block
            start = rng.randrange(12 * PAGE)
            self.assertEqual(ops.read(None, 5 * PAGE, start, h), data[start:start + 5 * PAGE])
        ops.release(None, h)
        h = ops.open("/file", os.O_RDONLY)
        for pos in range(0, len(data), PAGE):
            self.assertEqual(ops.read(None, PAGE, pos, h), data[pos:pos + PAGE])

    def test_process_exit_after_fsync_flush_or_release(self):
        for barrier in ("fsync", "flush", "release"):
            with self.subTest(barrier=barrier):
                child = subprocess.run(
                    [sys.executable, "-IB", __file__, "--crash", self.folder, barrier], timeout=30
                )
                self.assertEqual(child.returncode, 42)
                ops = self.mount()
                h = ops.open("/" + barrier, os.O_RDONLY)
                self.assertEqual(ops.read(None, PAGE + 4, 0, h), b"durable".ljust(PAGE, b"\0") + b"tail")
                ops.fs.close()


if __name__ == "__main__":
    if sys.argv[1:2] == ["--crash"]:
        mounted = connect(Path(sys.argv[2]))
        barrier = sys.argv[3]
        handle = mounted.create("/" + barrier, 0o600)
        mounted.write(None, b"dur", 0, handle)
        mounted.write(None, b"tail", PAGE, handle)
        mounted.write(None, b"able", 3, handle)
        if barrier == "fsync":
            mounted.fsync(None, 0, handle)
            mounted.write(None, b"uncommitted", 0, handle)
        elif barrier == "flush":
            mounted.flush(None, handle)
        else:
            mounted.release(None, handle)
        os._exit(42)  # Skip Python cleanup and SQLite connection shutdown.
    unittest.main(verbosity=2)
