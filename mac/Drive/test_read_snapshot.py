"""Exercise pinned reads against a gated in-memory gateway without a mount."""

import errno
import hashlib
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
from pathlib import Path
from unittest.mock import Mock, patch

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parents[1] / "scripts")]
import astra
from filesystem import FileSystem
from journal import PAGE

OLD, NEW = "a" * 64, "b" * 64
WARM = b"a" * PAGE + b"b" * PAGE
FILES = {OLD: {"clip": b"original", "warm": WARM}, NEW: {"clip": b"cut", "warm": WARM}}


def tree(pin):
    entries = [
        dict(path=p, kind="file", mode=0o600, mtime=1 if pin == OLD else 2,
             size=len(data), content_id=hashlib.sha256(data).hexdigest())
        for p, data in FILES[pin].items()
    ]
    return {"commit": pin, "entries": entries}


def fetch(pin, path, out, size, offset, count):
    out.write(FILES[pin][path][offset:offset + count])


class SnapshotRead(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        home = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        self.entered, self.release = threading.Event(), threading.Event()
        self.fail_first = False
        api, remote, self.reader = Mock(), Mock(), Mock()
        api.json.return_value = dict(branch="*", subtree=None, max_upload=4 << 20, small_ranges=True)
        api.tree.return_value = tree(OLD)
        api.read.side_effect = fetch
        remote.head.return_value = NEW
        remote.last_transition = (OLD, NEW)
        remote.tree.return_value = tree(NEW)
        self.reader.read.side_effect = self.gated
        stack.enter_context(patch.object(astra.Gateway, "session", side_effect=[remote, self.reader]))
        self.fs = stack.enter_context(closing(FileSystem(api, "main", home)))
        self.clip, self.warm = self.fs.lookup(1, "clip"), self.fs.lookup(1, "warm")
        self.pool = stack.enter_context(ThreadPoolExecutor(4))
        stack.callback(self.release.set)

    def gated(self, *args):
        self.entered.set()
        self.assertTrue(self.release.wait(10))
        self.reader.close.assert_not_called()
        if self.fail_first and self.reader.read.call_count == 1:
            raise astra.Interrupted("offline")
        fetch(*args)

    def park(self, ino=None, offset=0, count=64):
        job = self.pool.submit(self.fs.read_with_attrs, ino or self.clip, offset, count)
        self.assertTrue(self.entered.wait(5))
        return job

    def queued(self, method, *args):
        # Observe actual admission to the wait, even on a slow test host.
        entered = threading.Event()
        wait = self.fs._idle.wait

        def observe(timeout=None):
            entered.set()
            return wait(timeout)

        with patch.object(self.fs._idle, "wait", observe):
            job = self.pool.submit(method, *args)
            self.assertTrue(entered.wait(5))
        return job

    def test_warm_pages_and_metadata_pass_cold_fetch(self):
        fs = self.fs
        attrs = fs.getattr(self.warm)
        fs.read(self.warm, PAGE - 4, 8)
        cold = self.park()
        self.assertEqual(self.pool.submit(fs.getattr, self.warm).result(5), attrs)
        hit = self.pool.submit(fs.read_with_attrs, self.warm, PAGE - 2, 4)
        self.assertEqual(hit.result(5), (b"aabb", attrs))
        self.release.set()
        self.assertEqual(cold.result(5)[0], b"original")
        self.assertEqual(fs.read(self.clip, 0, 64), b"original")
        fs.api.read.assert_called_once()
        self.reader.read.assert_called_once()

    def test_refresh_preserves_snapshot_for_active_and_queued_reads(self):
        fs = self.fs
        expected = FILES[OLD]["clip"], fs.getattr(self.clip)
        cold = self.park()
        queued = self.queued(fs.read_with_attrs, self.clip, 0, 64)
        self.pool.submit(fs.refresh).result(5)
        current = fs.lookup(1, "clip")
        self.assertNotEqual(current, self.clip)
        self.release.set()
        self.assertEqual(cold.result(5), expected)
        self.assertEqual(queued.result(5), expected)
        self.reader.read.assert_called_once()
        with self.assertRaises(OSError) as stale:
            fs.read_with_attrs(self.clip, 0, 64)
        self.assertEqual(stale.exception.errno, errno.ESTALE)
        self.assertEqual(fs.read_with_attrs(current, 0, 64), (b"cut", fs.getattr(current)))

    def test_in_place_edit_does_not_change_captured_attrs(self):
        fs = self.fs
        before = fs.getattr(self.clip)
        cold = self.park()
        self.pool.submit(fs.write, self.clip, 0, b"longer edit").result(5)
        self.release.set()
        self.assertEqual(cold.result(5), (b"original", before))
        after = fs.getattr(self.clip)
        self.assertNotEqual(before["size"], after["size"])
        self.assertEqual(fs.read_with_attrs(self.clip, 0, 64), (b"longer edit", after))

    def test_close_drains_active_fetch_without_starting_another(self):
        self.fail_first = True
        cold = self.park()
        retry = self.queued(self.fs.read_with_attrs, self.clip, 0, 64)
        close = self.queued(self.fs.close)
        self.reader.close.assert_not_called()
        with self.assertRaises(OSError) as stale:
            self.fs.read_with_attrs(self.clip, 0, 64)
        self.assertEqual(stale.exception.errno, errno.ESTALE)
        self.release.set()
        with self.assertRaises(OSError) as failed:
            cold.result(5)
        self.assertEqual(failed.exception.errno, errno.ENETDOWN)
        with self.assertRaises(OSError) as cancelled:
            retry.result(5)
        self.assertEqual(cancelled.exception.errno, errno.ESTALE)
        self.reader.read.assert_called_once()
        close.result(5)
        self.reader.close.assert_called_once()

    def test_late_probe_keeps_full_page_filled_by_ordinary_read(self):
        probe = self.park(self.warm, 17, 8)
        self.assertEqual(self.pool.submit(self.fs.read, self.warm, 0, PAGE).result(5), WARM[:PAGE])
        self.release.set()
        self.assertEqual(probe.result(5)[0], WARM[17:25])
        self.assertEqual(self.fs.read_with_attrs(self.warm, 0, PAGE)[0], WARM[:PAGE])
        self.reader.read.assert_called_once()


if __name__ == "__main__":
    unittest.main()
