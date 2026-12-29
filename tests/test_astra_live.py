"""Linux write ordering, fault injection and recovery with a real SQLite WAL."""

import errno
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
        with patch.object(journal, "write", wraps=journal.write) as write:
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
        self.assertEqual(journal.edits()[0].size, 7 * PAGE + 1)
        for flag in (os.O_SYNC, os.O_DSYNC):
            sync = ops.open("/file", os.O_RDWR | flag | os.O_APPEND)
            ops.write(None, b"s", 0, sync)
            self.assertEqual(journal.edits()[0].size, ops.getattr(None, h)["st_size"])
        self.assertEqual(ops.read(None, 3, 8 * PAGE, h), b"zss")

    def test_interrupted_multi_page_write_and_offline_sync(self):
        original = b"x" * (4 * PAGE)
        ops = self.mount(original)
        h = ops.open("/file", os.O_RDWR)
        ops.write(None, b"AB", PAGE - 2, h)
        ops.write(None, b"d", 2 * PAGE + 6, h)
        self.assertEqual(ops.fs.status()["pending"], 1)
        ops.fs.pages.cache.clear()
        with patch.object(ops.fs.api, "read", side_effect=live.astra.Interrupted("offline")):
            with self.assertRaises(OSError) as failure:
                ops.write(None, b"BAD", PAGE - 1, h)
            self.assertEqual(failure.exception.errno, errno.ENETDOWN)
            self.assertEqual(ops.read(None, 3, PAGE - 3, h), b"xAB")
            with self.assertRaises(OSError):
                ops.read(None, 4, PAGE - 2, h)
            ops.fsync(None, 0, h)
        ops.fs.close()
        restarted = self.mount(original)
        journal = restarted.fs.journal
        with journal.freeze(restarted.fs.upload_pages, journal.edits()[0]) as snap:
            self.assertEqual(list(snap.patch_parts()), [(PAGE - 2, b"AB"), (2 * PAGE + 6, b"d")])
        h = restarted.open("/file", os.O_RDONLY)
        self.assertEqual(restarted.read(None, 5, PAGE - 2, h), b"ABxxx")

    def test_failed_barriers_keep_all_runs_and_retry_exactly_once(self):
        ops = self.mount()
        h = ops.create("/file", 0o600, os.O_RDWR | os.O_APPEND)
        ops.write(None, b"first", 0, h)
        ops.write(None, b"last", 2 * PAGE, h, append=False)
        journal = ops.fs.journal
        with patch.object(journal, "advance", side_effect=InterruptedError(errno.EINTR, "stop")):
            with self.assertRaises(InterruptedError):
                ops.fsync(None, 0, h)
            with self.assertRaises(InterruptedError):
                ops.flush(None, h)
            with self.assertRaises(InterruptedError):
                ops.truncate(None, 1, h)
            self.assertEqual(journal.edits()[0].size, 0)
            self.assertIsNone(journal.db.execute("SELECT 1 FROM pieces").fetchone())
            self.assertEqual(ops.read(None, 8, 2 * PAGE, h), b"last")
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
                self.assertEqual(ops.read(None, 100, 0, h), b"durable")
                ops.fs.close()


if __name__ == "__main__":
    if sys.argv[1:2] == ["--crash"]:
        mounted = connect(Path(sys.argv[2]))
        barrier = sys.argv[3]
        handle = mounted.create("/" + barrier, 0o600)
        mounted.write(None, b"dur", 0, handle)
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
