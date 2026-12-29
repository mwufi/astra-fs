"""Run with DRIFT_BIN to contend on pinned native readers over a synthetic in-memory SDK."""

import contextlib
import errno
import os
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import bench_reuse_frames as bench
import r2_native
from bridges import mount
from bridges.cloud.origin import Error, Origin


@unittest.skipUnless(os.getenv("DRIFT_BIN"), "requires native DRIFT_BIN")
class Turnover(unittest.TestCase):
    def setUp(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        binary = Path(os.environ["DRIFT_BIN"]).resolve(strict=True)
        self.sdk, self.base, self.cases = bench.fixture(root, binary)
        store = bench.FixtureStore(bench.BUCKET, bench.PREFIX, client=self.sdk)
        stack.enter_context(r2_native.transport(store))
        self.origin = stack.enter_context(contextlib.closing(Origin(store, binary, readers=2)))
        self.pool = stack.enter_context(ThreadPoolExecutor(max_workers=1))

    def check_read(self, view, target):
        pin, path, data = target
        self.assertEqual(view.id, pin)
        self.assertEqual(view.read(path, bench.START, bench.EDIT),
                         data[bench.START:bench.START + bench.EDIT])

    def check_gets(self, count):
        with self.sdk.lock:
            self.assertEqual((self.sdk.gets, self.sdk.size), (count, count * bench.FRAME))

    def test_same_pin_waiter_rechecks_cold_frame_after_first_fetch(self):
        entered, missed = threading.Event(), threading.Event()
        with self.origin.view(self.base[0]) as view:
            fetch, lookup = view._fetch, view._frames.get

            def blocked(*args):
                entered.set()
                self.assertTrue(missed.wait(5), "second reader did not see a cold frame")
                return fetch(*args)

            def observe(key):
                data = lookup(key)
                if data is None:
                    missed.set()
                return data

            with patch.object(view, "_fetch", blocked):
                first = self.pool.submit(self.check_read, view, self.base)
                self.assertTrue(entered.wait(5))
                with patch.object(view._frames, "get", observe):
                    self.check_read(view, self.base)
                first.result(timeout=5)
            self.check_gets(1)

    def test_rename_then_replace_evicts_frame_but_preserves_inflight_bytes(self):
        renamed, replacement = self.cases["rename"], self.cases["replace"]
        admitted, resume = threading.Event(), threading.Event()
        cache = self.origin._frames
        install = cache.install

        def pause_first(frames):
            install(frames)
            if not admitted.is_set():
                admitted.set()
                self.assertTrue(resume.wait(10), "first read never released")

        with (
            patch.object(mount, "MAX_FRAMES", 1),
            patch.object(cache, "install", pause_first),
            self.origin.view(self.base[0]) as old,
        ):
            child = old.reader.process
            first = self.pool.submit(self.check_read, old, self.base)
            try:
                self.assertTrue(admitted.wait(5))
                with self.origin.view(renamed[0]) as moved:
                    self.check_read(moved, renamed)
                    self.check_gets(1)
                    with self.assertRaises(Error) as busy:
                        self.origin.tree(replacement[0])
                    self.assertEqual(busy.exception.status, 503)
                # Only the renamed reader is idle. The new pin has different
                # content at the original path and displaces the original frame.
                with self.origin.view(replacement[0]) as new:
                    self.assertIsNone(moved.reader.process)
                    self.assertIsNone(child.poll())
                    self.check_read(new, replacement)
                    self.check_gets(2)
                    self.assertEqual(len(cache.blocks), 1)
            finally:
                resume.set()
            first.result(timeout=5)
            self.check_gets(2)

        # Reopening the rename retires the now-idle original. A fresh reader
        # can reuse the restored frame, but the closed handle stays invalid.
        with self.origin.view(renamed[0]) as moved:
            self.assertEqual(child.returncode, 0)
            self.check_read(moved, renamed)
            self.check_gets(3)
            with self.assertRaises(OSError) as closed:
                self.check_read(old, self.base)
            self.assertEqual(closed.exception.errno, errno.EBADF)
            with self.origin.view(self.base[0]) as reopened:
                self.check_read(reopened, self.base)
                self.check_gets(3)
        self.origin.close()
        self.assertFalse(cache.blocks)


if __name__ == "__main__":
    unittest.main()
