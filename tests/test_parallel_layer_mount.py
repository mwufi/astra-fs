"""Threaded callback tests. Set ASTRA_LAYER_BIN for real worker coverage.

On Linux also set DRIFT_TEST_FUSE=1 to run the opt-in kernel cases.
"""

import contextlib
import errno
import os
from pathlib import Path
import subprocess
import sys
import threading
import types
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "scripts"), str(ROOT / "tests")]
import layer_mount as mount
from layer_client import Layer
from layer_group import GroupLayer
import test_layer_mount as basic
from test_layer_group import held


@contextlib.contextmanager
def stalled(client, method, *, after=False):
    entered, release = threading.Event(), threading.Event()
    original = getattr(client, method)

    def pause(*args):
        if after:
            result = original(*args)
        entered.set()
        if not release.wait(10):
            raise AssertionError("stalled callback timed out")
        return result if after else original(*args)

    with patch.object(client, method, pause):
        try:
            yield entered, release
        finally:
            release.set()


class Parallel(basic.LayerCase):
    def connect(self, client=None):
        return mount.Operations(client or basic.Memory(None, self.root), mount.register(self.root))

    @unittest.skipIf(os.getuid() == 0, "mount launcher requires an ordinary user")
    def test_threading_and_group_client_are_opt_in(self):
        point = self.root.parent / (self.root.name + "-mount")
        point.mkdir(mode=0o700)
        self.addCleanup(point.rmdir)
        fuse = types.SimpleNamespace(fuse_version_major=3, FUSE=Mock())
        for grouped in (False, True):
            args = ["--bin", sys.executable, "--root", str(self.root), "--mountpoint", str(point)]
            if grouped:
                args.append("--group-sync")
            with (
                patch.object(sys, "platform", "linux"),
                patch.object(Path, "is_char_device", return_value=True),
                patch.object(mount.shutil, "which", return_value="fusermount3"),
                patch.object(mount, "mounted", return_value=False),
                patch.dict(sys.modules, mfusepy=fuse),
                patch.dict(os.environ),
                patch("layer_client.Layer", wraps=basic.Memory) as single,
                patch("layer_group.GroupLayer", wraps=basic.Memory) as group,
            ):
                self.assertEqual(mount.main(args), 0)
                self.assertEqual((single.call_count, group.call_count), (int(not grouped), int(grouped)))
            options = fuse.FUSE.call_args.kwargs
            self.assertEqual(options["nothreads"], not grouped)
            self.assertFalse(options.get("allow_other"))
            for key in ("direct_io", "default_permissions", "nosuid", "nodev", "noexec"):
                self.assertTrue(options[key], key)
            for key in ("attr_timeout", "entry_timeout", "negative_timeout"):
                self.assertEqual(options[key], 0)

    def test_delayed_reply_cannot_clear_newer_write(self):
        ops = self.connect()
        a = ops.open("/volume", os.O_RDWR)
        b = ops.open("/file-2", os.O_RDWR)
        ops.write(None, b"before", 0, a)
        with ThreadPoolExecutor(1) as pool, stalled(ops.client, "sync", after=True) as (entered, go):
            old = pool.submit(ops.fsync, None, 0, a)
            self.assertTrue(entered.wait(5))
            ops.write(None, b"later", 0, b)
            go.set()
            self.assertEqual(old.result(5), 0)
        self.assertTrue(ops.dirty)
        ops.flush(None, b)
        ops.flush(None, b)
        self.assertEqual(ops.client.syncs, 2)
        self.assertFalse(ops.dirty)

    def test_read_flush_and_release_wait_for_admitted_write(self):
        ops = self.connect()
        h = ops.open("/volume", os.O_RDWR | os.O_SYNC)
        other = ops.open("/volume", os.O_WRONLY)
        wait = ops._state.wait
        waiting = [threading.Event() for _ in range(3)]
        threads = set()

        def observed():
            threads.add(threading.get_ident())
            waiting[len(threads) - 1].set()
            return wait()

        with (
            ThreadPoolExecutor(4) as pool,
            patch.object(ops._state, "wait", observed),
            stalled(ops.client, "write") as (entered, go),
        ):
            write = pool.submit(ops.write, None, b"new", 42, h)
            self.assertTrue(entered.wait(5))
            read = pool.submit(ops.read, None, 3, 42, h)
            flush = pool.submit(ops.flush, None, other)
            self.assertTrue(waiting[1].wait(5))
            release = pool.submit(ops.release, None, h)
            self.assertTrue(waiting[2].wait(5))
            self.error(errno.EBADF, ops.getattr, None, h)
            self.assertFalse(release.done())
            go.set()
            self.assertEqual(write.result(5), 3)
            self.assertEqual(read.result(5), b"new")
            self.assertEqual(flush.result(5), 0)
            self.assertEqual(release.result(5), 0)
        self.assertFalse(ops.dirty)
        self.assertGreaterEqual(ops.client.syncs, 1)
        self.error(errno.EBADF, ops.release, None, h)
        ops.release(None, other)
        self.assertFalse(ops._users)

    def test_failed_write_and_failed_close_release_waiters(self):
        ops = self.connect()
        h = ops.open("/volume", os.O_RDWR | os.O_DSYNC)
        with patch.object(ops.client, "write", return_value=0):
            self.error(errno.EIO, ops.write, None, b"x", 0, h)
        self.assertFalse(ops._pending)
        with patch.object(ops.client, "sync", side_effect=BrokenPipeError()):
            self.error(errno.EIO, ops.write, None, b"x", 0, h)
            self.error(errno.EIO, ops.flush, None, h)
        self.assertTrue(ops.dirty)
        self.assertEqual(ops.flush(None, h), 0)
        self.assertFalse(ops.dirty)
        ops.release(None, h)

    @unittest.skipUnless(basic.BINARY, "requires native layer")
    def test_eight_writers_repeated_open_read_flush_release(self):
        expected = bytearray(self.original[1])
        gate = threading.Barrier(8, timeout=10)

        def writer(i):
            handles = set()
            for step in range(12):
                gate.wait()
                flags = (0, os.O_SYNC, os.O_DSYNC)[(step + i) % 3]
                h = ops.open("/volume", os.O_RDWR | flags)
                handles.add(h)
                offset = (step * 8 + i) * 512
                data = bytes([i + step]) * 512
                self.assertEqual(ops.write(None, data, offset, h), 512)
                self.assertEqual(ops.read(None, 512, offset, h), data)
                ops.flush(None, h)
                ops.release(None, h)
                self.error(errno.EBADF, ops.flush, None, h)
                expected[offset:offset + 512] = data
            return handles

        with GroupLayer(basic.BINARY, self.root) as client:
            ops = self.connect(client)
            with ThreadPoolExecutor(8) as pool:
                ids = set().union(*pool.map(writer, range(8)))
            self.assertEqual(len(ids), 96)
            self.assertFalse(ops.handles or ops._users or ops._pending or ops.dirty)
            with Layer(basic.BINARY, self.root, readonly=True) as reader:
                self.assertEqual(reader.read(1, 0, len(expected)), expected)

    @unittest.skipUnless(basic.BINARY, "requires native layer")
    def test_eight_callbacks_share_success_and_failure(self):
        with GroupLayer(basic.BINARY, self.root) as client:
            ops = self.connect(client)
            a = ops.open("/volume", os.O_RDWR)
            b = ops.open("/file-2", os.O_RDWR)
            for failure in (False, True):
                ops.write(None, b"next" if failure else b"good", 0, a)
                ops.write(None, b"other", 0, b)
                if failure:
                    (self.root / "layer.init").unlink()
                with ThreadPoolExecutor(8) as pool, held(client, "sync", 7) as controls:
                    entered, waiting, go, calls = controls
                    tasks = [pool.submit(ops.flush, None, b) if i % 2 else
                             pool.submit(ops.fsync, None, i // 2 % 2, a) for i in range(8)]
                    self.assertTrue(entered.wait(5))
                    self.assertTrue(waiting[-1].wait(5))
                    go.set()
                    if failure:
                        self.assertEqual([t.exception(5).errno for t in tasks], [errno.EIO] * 8)
                    else:
                        self.assertEqual([t.result(5) for t in tasks], [0] * 8)
                self.assertEqual(calls, ["sync"])
                self.assertEqual(ops.dirty, failure)
                if not failure:
                    with Layer(basic.BINARY, self.root, readonly=True) as reader:
                        self.assertEqual(reader.read(1, 0, 4), b"good")
                        self.assertEqual(reader.read(2, 0, 5), b"other")
            self.error(errno.EBADF, ops.flush, None, b)
            ops.release(None, a)
            ops.release(None, b)


@unittest.skipUnless(sys.platform == "linux" and basic.BINARY and os.getenv("DRIFT_TEST_FUSE") == "1",
                     "requires Linux FUSE 3 and native layer")
class Kernel(basic.Kernel):
    @contextlib.contextmanager
    def mounted(self, **options):
        # Reuse the existing lifetime, unmount and SIGKILL checks unchanged.
        popen = subprocess.Popen

        def launch(command, **kwargs):
            self.assertEqual(command[2], ROOT / "scripts/layer_mount.py")
            return popen([*command, "--group-sync"], **kwargs)

        with contextlib.ExitStack() as stack:
            with patch.object(subprocess, "Popen", launch):
                result = stack.enter_context(super().mounted(**options))
            yield result

    def test_eight_writers_and_duplicate_close(self):
        expected = {i: bytearray(data) for i, data in self.original.items()}
        gate = threading.Barrier(8, timeout=15)

        def writer(i):
            ident, offset = 1 + i % 2, i // 2 * 4096
            data = bytes([i + 1]) * 4096
            path = point / ("volume" if ident == 1 else "file-2")
            fd = os.open(path, os.O_RDWR)
            try:
                gate.wait()
                self.assertEqual(os.pwrite(fd, data, offset), len(data))
                gate.wait()
                if i % 3 == 0:
                    os.close(os.dup(fd))
                elif i % 3 == 1:
                    os.fdatasync(fd)
                else:
                    os.fsync(fd)
                self.assertEqual(os.pread(fd, len(data), offset), data)
                return ident, offset, data
            finally:
                os.close(fd)

        with self.mounted() as (point, _):
            with ThreadPoolExecutor(8) as pool:
                for ident, offset, data in pool.map(writer, range(8)):
                    expected[ident][offset:offset + len(data)] = data
            with self.mounted(readonly=True) as (peer, _):
                self.compare(peer, expected)
        with self.mounted(readonly=True) as (cold, _):
            self.compare(cold, expected)


if __name__ == "__main__":
    unittest.main(verbosity=2)
