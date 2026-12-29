"""Real ALOG/02 grouping tests. Set ASTRA_LAYER_BIN and add --bench for timings."""

import errno
import json
import math
import os
import random
import signal
import statistics
import struct
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from time import perf_counter_ns
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from layer_client import Layer
from layer_group import GroupLayer

BINARY = os.environ.get("ASTRA_LAYER_BIN")


def provision(root, bodies):
    base = root / "base"
    base.mkdir(mode=0o700)
    for ident, body in bodies.items():
        (base / str(ident)).write_bytes(body)


def batches(root):
    raw = (root / "layer.wal").read_bytes()
    if raw[:8] != b"ALOG/02\n":
        raise AssertionError("unexpected WAL format")
    pos, counts = 40, []
    while pos < len(raw):
        magic, at, size, count = struct.unpack_from("<8sQQQ", raw, pos)
        if magic != b"BATCH/1\n" or at != pos or size < 96 or not count:
            raise AssertionError("invalid WAL batch")
        counts.append(count)
        pos += size
    if pos != len(raw):
        raise AssertionError("partial batch")
    return counts


def kill(client):
    client.process.kill()
    if client.process.wait(timeout=5) != -signal.SIGKILL:
        raise AssertionError("worker did not die by SIGKILL")
    try:
        client.close()
    except OSError:
        pass  # The worker died before STOP could be delivered.


@contextmanager
def held(client, method, count):
    """Hold the first native call until the other threads are actually waiting."""
    entered, release = threading.Event(), threading.Event()
    waiting = [threading.Event() for _ in range(count)]
    native, wait = getattr(Layer, method), client._state.wait
    blocked, calls = set(), []

    def pause(*args):
        calls.append(method)
        entered.set()
        if not release.wait(10):
            raise AssertionError("held call timed out")
        return native(*args)

    def track():
        blocked.add(threading.get_ident())
        waiting[len(blocked) - 1].set()
        return wait()

    with patch.object(Layer, method, pause), patch.object(client._state, "wait", track):
        try:
            yield entered, waiting, release, calls
        finally:
            release.set()


@unittest.skipUnless(BINARY, "set ASTRA_LAYER_BIN for native grouping tests")
class Group(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.original = {1: b"a" * 8192, 2: b"b" * 8192}
        provision(self.root, self.original)
        self.writer = GroupLayer(BINARY, self.root)
        self.addCleanup(self.writer.close)
        self.assertEqual(self.writer.size(1), 8192)

    def replay(self, expected):
        with Layer(BINARY, self.root, readonly=True) as reader:
            for ident, data in expected.items():
                self.assertEqual(reader.read(ident, 0, len(data) + 1), data)
                self.assertEqual((self.root / "base" / str(ident)).read_bytes(), self.original[ident])

    def test_eight_callers_exclude_late_write_even_after_kill(self):
        c = self.writer
        c.write(1, 4094, b"first")
        c.write(1, 4095, b"overlap")
        c.write(2, 0, b"other")
        expected = {1: b"a" * 4094 + b"foverlap" + b"a" * 4090, 2: b"other" + b"b" * 8187}
        with ThreadPoolExecutor(9) as pool:
            with held(c, "sync", 8) as (entered, waiting, release, calls):
                syncs = [pool.submit(c.sync) for _ in range(8)]
                self.assertTrue(entered.wait(5))
                late = pool.submit(c.write, 1, 4094, b"late")
                self.assertTrue(waiting[-1].wait(5))
                self.assertFalse(late.done())
                release.set()
                self.assertEqual([s.result(5) for s in syncs], [None] * 8)
            self.assertEqual(late.result(5), 4)
        self.assertEqual(calls, ["sync"])
        self.assertEqual(c.read(1, 4094, 4), b"late")
        self.assertEqual(batches(self.root), [3])
        self.replay(expected)
        kill(c)
        self.replay(expected)

    def test_pending_write_drains_before_sync_and_close(self):
        c = self.writer
        with ThreadPoolExecutor(3) as pool:
            with held(c, "write", 2) as (entered, waiting, release, _):
                write = pool.submit(c.write, 1, 0, b"data")
                self.assertTrue(entered.wait(5))
                sync = pool.submit(c.sync)
                self.assertTrue(waiting[0].wait(5))
                close = pool.submit(c.close)
                self.assertTrue(waiting[-1].wait(5))
                release.set()
                self.assertEqual(write.result(5), 4)
            sync.result(5)
            close.result(5)
        self.assertEqual(c.process.returncode, 0)
        self.assertEqual(batches(self.root), [1])
        self.replay(self.original | {1: b"data" + b"a" * 8188})
        with self.assertRaises(OSError):
            c.write(1, 0, b"late")

    def test_shared_failure_does_not_retry_or_flush_on_close(self):
        c = self.writer
        c.write(1, 0, b"uncertain")
        marker = self.root / "layer.init"
        missing = marker.rename(self.root / "moved")
        with ThreadPoolExecutor(9) as pool:
            with held(c, "sync", 8) as (entered, waiting, release, calls):
                syncs = [pool.submit(c.sync) for _ in range(8)]
                self.assertTrue(entered.wait(5))
                late = pool.submit(c.write, 2, 0, b"late")
                self.assertTrue(waiting[-1].wait(5))
                release.set()
                errors = [s.exception(5) for s in syncs]
            self.assertEqual([e.errno for e in errors], [errno.EIO] * 8)
            self.assertEqual(len(set(map(str, errors))), 1)
            self.assertEqual(late.exception(5).errno, errno.EBADF)
        self.assertEqual(calls, ["sync"])
        self.assertIsNotNone(c.process.returncode)
        missing.rename(marker)
        c.close()
        self.assertEqual(batches(self.root), [])
        self.replay(self.original)

    def test_close_waiting_for_a_failed_barrier_reports_it(self):
        c = self.writer
        c.write(1, 0, b"pending")
        (self.root / "layer.init").unlink()
        with ThreadPoolExecutor(2) as pool:
            with held(c, "sync", 1) as (entered, waiting, release, _):
                sync = pool.submit(c.sync)
                self.assertTrue(entered.wait(5))
                close = pool.submit(c.close)
                self.assertTrue(waiting[0].wait(5))
                release.set()
                for request in (sync, close):
                    self.assertEqual(request.exception(5).errno, errno.EIO)
        self.assertEqual(batches(self.root), [])

    def test_interrupted_leader_aborts_without_stop(self):
        c = self.writer
        c.write(1, 0, b"pending")
        with patch.object(Layer, "sync", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                c.sync()
        self.assertIsNotNone(c.process.returncode)
        c.close()
        self.replay(self.original)

    def test_distinct_generations_and_clean_revalidation(self):
        c = self.writer
        for i in range(2):
            c.write(1, 0, bytes([i]))
            c.sync()
            self.replay(self.original | {1: bytes([i]) + b"a" * 8191})
        self.assertEqual(batches(self.root), [1, 1])
        (self.root / "layer.init").unlink()
        with self.assertRaises(OSError) as caught:
            c.sync()
        self.assertEqual(caught.exception.errno, errno.EIO)

    def test_stop_and_readonly(self):
        with self.writer as c:
            c.write(2, 4, b"end")
        c.close()
        with GroupLayer(BINARY, self.root, readonly=True) as view:
            self.assertEqual(view.read(2, 0, 8), b"bbbbendb")
            with self.assertRaises(OSError) as caught:
                view.write(1, 0, b"x")
            self.assertEqual(caught.exception.errno, errno.EROFS)
            view.sync()


def measure(root, client, workers, rendezvous, rounds=64):
    # Adjacent writes overlap by 128 bytes with identical data in the overlap.
    # Give each round fresh space so replay checks every round in full.
    stride = 4096 - 128
    span = stride * workers + 128
    expected = random.Random(909).randbytes(rounds * span)
    base = bytes(len(expected))
    provision(root, {1: base})
    gate = threading.Barrier(workers, timeout=10)
    calls = []

    class Counted(client):
        def _call(self, op, *args):
            if op == b"SYNC":
                calls.append(1)
            return super()._call(op, *args)

    def worker(index):
        samples = []
        for i in range(rounds):
            pos = i * span + index * stride
            data = expected[pos:pos + 4096]
            gate.wait()
            begin = perf_counter_ns()
            if c.write(1, pos, data) != len(data):
                raise AssertionError("short write")
            if rendezvous:
                gate.wait()
            before = perf_counter_ns()
            c.sync()
            samples.append((begin, before, perf_counter_ns()))
        return samples

    with Counted(BINARY, root) as c:
        c.size(1)
        with ThreadPoolExecutor(workers) as pool:
            results = list(pool.map(worker, range(workers)))
        kill(c)
    with Layer(BINARY, root, readonly=True) as observer:
        if observer.read(1, 0, len(expected)) != expected or (root / "base/1").read_bytes() != base:
            raise AssertionError("cold replay mismatch")
    counts = batches(root)
    if sum(counts) != rounds * workers:
        raise AssertionError("wrong WAL record count")
    windows = [max(e for _, _, e in row) - min(b for b, _, _ in row) for row in zip(*results)]
    syncs = sorted(e - s for thread in results for _, s, e in thread)
    return dict(client=client.__name__, workers=workers, rendezvous=rendezvous, rounds=rounds,
                sync_calls=len(calls), dirty_batches=len(counts), elapsed_ms=round(sum(windows) / 1e6, 3),
                sync_p50_us=round(statistics.median(syncs) / 1000, 2),
                sync_p95_us=round(syncs[math.ceil(.95 * len(syncs)) - 1] / 1000, 2))


def bench():
    if not BINARY:
        raise SystemExit("set ASTRA_LAYER_BIN")
    for trial in range(6):
        for workers, rendezvous in ((1, False), (8, True), (8, False)):
            for client in ((GroupLayer, Layer) if trial % 2 else (Layer, GroupLayer)):
                with tempfile.TemporaryDirectory() as tmp:
                    row = measure(Path(tmp).resolve(), client, workers, rendezvous)
                    print(json.dumps(dict(trial=trial + 1, **row)), flush=True)


if __name__ == "__main__":
    if sys.argv[1:] == ["--bench"]:
        bench()
    else:
        unittest.main(verbosity=2)
