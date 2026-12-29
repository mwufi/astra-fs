"""NFS call ordering on one protocol instance, without sockets or a mount."""

import errno
import os
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import Mock, patch

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parents[1] / "scripts")]
import astra
from filesystem import FileSystem
from nfs import _NFS, _Protocol, _opaque, _q, _u

READ = _q(0) + _u(8)
TIMEOUT = 5  # Deadlock guard only.


class RpcOrder(unittest.TestCase):
    def setUp(self):
        self.stack = stack = ExitStack()
        self.addCleanup(stack.close)
        folder = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        self.entered, self.release = threading.Event(), threading.Event()
        self.error = None
        self.reader = Mock()
        self.reader.read.side_effect = self.fetch
        api = Mock()
        api.json.return_value = dict(branch="*", subtree=None, max_upload=1024)
        entries = [dict(path=p, kind="file", size=4, mode=0o600, mtime=1, content_id=str(i) * 64)
                   for i, p in enumerate(("cold", "warm"))]
        api.tree.return_value = dict(commit="a" * 64, entries=entries)
        stack.enter_context(patch.object(astra.Gateway, "session", side_effect=[Mock(), self.reader]))
        self.fs = FileSystem(api, "main", folder)
        stack.callback(self.fs.close)
        self.rpc = _Protocol(self.fs, True, folder)
        self.cold, self.warm = (self.fs.lookup(1, p) for p in ("cold", "warm"))
        self.pool = stack.enter_context(ThreadPoolExecutor(max_workers=4))
        stack.callback(self.release.set)

    def fetch(self, pin, path, out, size, start, count):
        if path == "cold":
            self.entered.set()
            if not self.release.wait(3 * TIMEOUT):
                raise TimeoutError("cold fetch never released")
            if self.error:
                raise self.error
        out.write(path.encode()[start:start + count])

    def call(self, xid, proc, ino, body=b"", status=0):
        creds = _u(0) + _opaque(b"local") + _u(os.geteuid(), os.getegid(), 0)
        header = _u(xid, 0, 2, _NFS, 3, proc, 1) + _opaque(creds) + _u(0, 0)
        reply = self.rpc.request(header + _opaque(self.rpc.handle(ino)) + body)
        self.assertEqual(reply[:28], _u(xid, 1, 0, 0, 0, 0, status))
        return reply[28:]

    def blocked_read(self, status=0):
        future = self.pool.submit(self.call, 1, 6, self.cold, READ, status)
        self.assertTrue(self.entered.wait(TIMEOUT))
        return future

    def draining(self, condition, fn, *args):
        # Observe entry into the real drain wait before testing admission or cleanup.
        waiting, wait = threading.Event(), condition.wait

        def observe(timeout=None):
            waiting.set()
            self.assertTrue(wait(timeout or TIMEOUT), "drain was never notified")

        self.stack.enter_context(patch.object(condition, "wait", observe))
        future = self.pool.submit(fn, *args)
        if not waiting.wait(TIMEOUT):
            future.result(TIMEOUT)
            self.fail("operation did not wait for the in-flight READ")
        return future

    def test_cached_read_and_getattr_pass_a_miss(self):
        warm = self.rpc._post(self.warm) + _u(4, 1) + _opaque(b"warm")
        attr = self.rpc._post(self.cold)[4:]
        self.assertEqual(self.call(2, 6, self.warm, READ), warm)
        miss = self.blocked_read()
        hit = self.pool.submit(self.call, 3, 6, self.warm, READ)
        stat = self.pool.submit(self.call, 4, 1, self.cold)
        self.assertEqual(hit.result(TIMEOUT), warm)
        self.assertEqual(stat.result(TIMEOUT), attr)
        self.assertFalse(miss.done())
        self.release.set()
        self.assertEqual(miss.result(TIMEOUT), _u(1) + attr + _u(4, 1) + _opaque(b"cold"))
        self.assertEqual([c.args[1] for c in self.reader.read.call_args_list], ["warm", "cold"])

    def test_write_drains_read_and_replays_once(self):
        before = self.rpc._post(self.cold)
        miss = self.blocked_read()
        request = (2, 7, self.cold, _q(0) + _u(5, 0) + _opaque(b"after"))
        with patch.object(self.fs, "write", wraps=self.fs.write) as write:
            first = self.draining(self.rpc._idle, self.call, *request)
            # Observe both clients contending on the writer's actual admission lock.
            lock, queued = self.rpc.lock, threading.Barrier(3, timeout=TIMEOUT)

            class Admission:
                def __enter__(self):
                    if not lock.acquire(False):
                        queued.wait()
                        lock.acquire()

                def __exit__(self, *exc):
                    lock.release()

            with patch.object(self.rpc, "lock", Admission()):
                retry = self.pool.submit(self.call, *request)
                later = self.pool.submit(self.call, 3, 6, self.cold, READ)
                queued.wait()
            write.assert_not_called()
            self.release.set()
            self.assertEqual(miss.result(TIMEOUT), before + _u(4, 1) + _opaque(b"cold"))
            result = first.result(TIMEOUT)
            self.assertEqual(result[-16:], _u(5, 2) + self.rpc.verifier)
            self.assertEqual(retry.result(TIMEOUT), result)
            self.assertEqual(later.result(TIMEOUT), self.rpc._post(self.cold) + _u(5, 1) + _opaque(b"after"))
            write.assert_called_once_with(self.cold, 0, b"after")

    def test_shutdown_drains_failed_read(self):
        self.error = OSError(errno.EACCES, "private")
        miss = self.blocked_read(status=13)
        closing = self.draining(self.fs._idle, self.fs.close)
        self.reader.close.assert_not_called()
        self.release.set()
        self.assertEqual(miss.result(TIMEOUT), _u(0))
        closing.result(TIMEOUT)
        self.reader.close.assert_called_once_with()
        self.assertEqual(self.rpc._reads, 0)
        self.assertEqual(self.call(2, 1, self.cold, status=70), b"")


if __name__ == "__main__":
    unittest.main()
