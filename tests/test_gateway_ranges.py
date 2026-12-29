"""Sparse drive reads stay pinned, honest about coverage and bounded in memory."""

from __future__ import annotations

import contextlib
import random
import socket
import sys
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "scripts"), str(ROOT / "mac/Drive"), str(ROOT / "tests")]

import astra
import test_astra_gateway as gateway
from filesystem import FileSystem
from journal import PAGE, Pages


class Ranges(unittest.TestCase):
    def setUp(self):
        self.body = random.Random(52).randbytes(12 * PAGE + 691)
        self.calls = []
        self.pages = Pages(self, budget=4 * PAGE, small_ranges=True)

    def read(self, pin, path, stream, size, offset, length):
        self.calls.append((offset, length))
        self.assertEqual(size, len(self.body))
        self.assertTrue(0 <= offset < offset + length <= size)
        stream.write(self.body[offset : offset + length])

    def check(self, start, count, *, pin="a", path="clip"):
        size = len(self.body)
        end = min(start + count, size)
        actual = self.pages.part(pin, path, size, start, end)
        self.assertEqual(actual, self.body[start:end])
        self.assertLessEqual(len(self.pages.cache), self.pages.limit)

    def test_probe_subset_pins_and_paths(self):
        self.check(101, 4096)
        self.check(101, 4096)
        self.check(102, 31)
        self.assertIsNone(self.pages.cached("a", "clip", 0))
        self.assertEqual(self.calls, [(101, 4096)])
        self.check(101, 4096, pin="b")
        self.check(101, 4096, path="other")
        self.assertEqual(self.calls, [(101, 4096)] * 3)
        self.check(33, 64)
        self.assertEqual(self.calls[-1], (0, PAGE))
        self.assertEqual(self.pages.cached("a", "clip", 0), self.body[:PAGE])
        self.check(101, 4096)
        self.assertEqual(self.pages.received, 3 * 4096 + PAGE)

    def test_sequential_promotion_and_sparse_recovery(self):
        for start in range(0, 4 * PAGE, 4096):
            self.check(start, 4096)
        self.assertEqual(self.calls, [(index * PAGE, PAGE) for index in range(4)])
        self.assertEqual(self.pages.received, 4 * PAGE)
        self.check(6 * PAGE, 8)
        self.check(10 * PAGE + 1, 8)
        self.assertEqual(self.calls[-1], (10 * PAGE + 1, 8))

    def test_waiting_miss_keeps_full_page_promotion(self):
        fs = FileSystem.__new__(FileSystem)
        fs.pages = self.pages
        fs.lock = threading.RLock()
        fs._idle = threading.Condition(fs.lock)
        fs._reads = 0
        fs.closed = fs._fetching = False
        entered, release = threading.Event(), threading.Event()

        def gated(pin, path, *args):
            if path == "other":
                entered.set()
                self.assertTrue(release.wait(3))
            self.read(pin, path, *args)

        fs._reader = SimpleNamespace(read=gated)

        def cold_read():
            with fs.lock:
                return fs._pinned_part("a", "other", len(self.body), 0, 4096)

        self.check(0, 4096)
        with ThreadPoolExecutor(1) as pool:
            cold = pool.submit(cold_read)
            self.assertTrue(entered.wait(3))
            with fs.lock:
                self.check(PAGE - 4096, 4096)
                # The cold read cannot clear its busy flag until this miss waits.
                release.set()
                got = fs._pinned_part("a", "clip", len(self.body), PAGE + 4096, PAGE + 8192)
            self.assertEqual(cold.result(), self.body[:4096])
        self.assertEqual(got, self.body[PAGE + 4096:PAGE + 8192])
        self.check(PAGE + 8192, 4096)
        self.assertEqual(self.calls, [(0, PAGE), (0, PAGE), (PAGE, PAGE)])
        self.assertEqual(self.pages.received, 3 * PAGE)

    def test_partial_tail_and_mixed_multi_page_reads(self):
        self.check(12 * PAGE + 5, 16)
        self.check(11 * PAGE, 2 * PAGE)
        self.assertEqual(self.pages.cached("a", "clip", 12 * PAGE), self.body[12 * PAGE :])
        self.check(len(self.body) - 1, 33)
        self.check(4 * PAGE - 3, 10)
        self.assertEqual(self.calls[-1], (3 * PAGE, 2 * PAGE))
        self.check(9 * PAGE, 40)
        self.check(9 * PAGE, 3 * PAGE)
        self.assertEqual(self.pages.cached("a", "clip", 9 * PAGE), self.body[9 * PAGE : 10 * PAGE])

    def test_failed_promotion_keeps_only_verified_prefix(self):
        self.check(PAGE, 4096)
        for first, count in ((PAGE + 4096, 10), (5 * PAGE, 40)):
            with patch.object(self, "read", return_value=None), self.assertRaises(OSError):
                self.check(first, count)
            with patch.object(self, "read", side_effect=astra.Error("invalid range")):
                with self.assertRaises(astra.Error):
                    self.check(first, count)
                self.check(PAGE, 4096)
        self.assertIsNone(self.pages.cached("a", "clip", PAGE))
        self.assertEqual(self.pages.received, 4096)
        self.check(PAGE + 4096, 10)
        self.assertEqual(self.pages.received, PAGE)

    def test_unaligned_random_reads_and_lru(self):
        rng = random.Random(817)
        for _ in range(500):
            size = rng.choice((0, 1, 64, 4096, PAGE // 8, PAGE, 8 * PAGE))
            self.check(rng.randrange(len(self.body)), size)
        self.assertEqual(self.pages.received, sum(n for _, n in self.calls))
        self.pages = Pages(self, budget=PAGE, small_ranges=True)
        self.calls.clear()
        self.check(8, 17)
        self.check(PAGE + 8, 17)
        self.check(8, 17)
        self.assertEqual(self.calls, [(8, 17), (PAGE + 8, 17), (8, 17)])

    def test_invalid_ranges_cannot_loop_at_end_of_file(self):
        size = len(self.body)
        for start, end in ((-1, 0), (4, 2), (size, size + 1)):
            with self.assertRaises(OSError):
                self.pages.part("a", "clip", size, start, end)
        self.assertFalse(self.calls)

    def gateway(self):
        lab = gateway.GatewayTest()
        self.addCleanup(lab.doCleanups)
        lab.setUp()
        lab.publish(lab.spec("clip", self.body), self.body)
        return lab, f"http://127.0.0.1:{lab.server.server_port}"

    def test_patch_after_probe_preserves_unseen_bytes_and_new_zeros(self):
        lab, url = self.gateway()
        with (
            contextlib.closing(astra.Gateway(url, lab.tokens / "agent.token")) as api,
            contextlib.closing(FileSystem(api, "main", lab.root.resolve() / "drive")) as fs,
        ):
            ino = fs.lookup(1, "clip")
            self.assertEqual(fs.read(ino, 37, 4096), self.body[37 : 37 + 4096])
            self.assertIsNone(fs.pages.cached(fs.pin, "clip", 0))
            fs.write(ino, 65536, bytes(19))
            self.assertTrue(fs.synchronize(force=True))
            self.assertEqual(
                fs.read(ino, 0, PAGE),
                self.body[:65536] + bytes(19) + self.body[65555:PAGE],
            )

    def test_gateway_negotiation_and_socket_option(self):
        lab, url = self.gateway()
        actual = []
        handler = lab.server.RequestHandlerClass
        setup = handler.setup

        def inspect(request):
            setup(request)
            actual.append(request.connection.getsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY))

        for legacy in (True, False):
            with contextlib.ExitStack() as stack:
                stack.enter_context(patch.object(handler, "setup", inspect))
                api = stack.enter_context(
                    contextlib.closing(astra.Gateway(url, lab.tokens / "agent.token"))
                )
                access = api.json("access")
                self.assertIs(access["small_ranges"], True)
                if legacy:
                    del access["small_ranges"]
                original = api.json

                def query(name, access=access, original=original):
                    return access if name == "access" else original(name)

                stack.enter_context(patch.object(api, "json", query))
                fs = stack.enter_context(
                    contextlib.closing(
                        FileSystem(api, "main", lab.root.resolve() / "drive", writable=False)
                    )
                )
                ino = fs.lookup(1, "clip")
                for _ in range(2):
                    self.assertEqual(fs.read(ino, 1337, 4096), self.body[1337 : 1337 + 4096])
                self.assertEqual(fs.pages.received, PAGE if legacy else 4096)
        self.assertTrue(actual)
        # Darwin returns a nonzero bit mask, Linux typically returns 1.
        self.assertTrue(all(actual))


if __name__ == "__main__":
    unittest.main(verbosity=2)
