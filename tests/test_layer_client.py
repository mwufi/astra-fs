"""Set ASTRA_LAYER_BIN to also exercise the real daemon in private temporary roots."""

import errno
import os
import random
import signal
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from layer_client import Layer, MAX_IO

BINARY = os.environ.get("ASTRA_LAYER_BIN")


PEER = r"""
import struct, sys, time
from pathlib import Path
root = Path(sys.argv[1])
mode = (root / "mode").read_text()
if mode == "observer":
    assert sys.argv[2:] == ["--read-only"]
else:
    assert len(sys.argv) == 2
data = bytearray((root / "base/1").read_bytes())
inp, out = sys.stdin.buffer, sys.stdout.buffer
while frame := inp.read(24):
    op, ident, pos, size = struct.unpack("<4sIQQ", frame)
    with (root / "ops").open("ab") as f:
        f.write(op)
    payload = b""
    if op in (b"SYNC", b"STOP"):
        assert not (ident or pos or size)
    else:
        assert ident == 1
        if op == b"READ":
            payload = data[pos:pos+size]
        elif op == b"STAT":
            assert not (pos or size)
            payload = struct.pack("<Q", len(data))
        elif op == b"WRIT":
            data[pos:pos+size] = inp.read(size)
        else:
            raise ValueError(op)
    if mode == "stall":
        time.sleep(20)
    reply = struct.pack("<IQ", 0, len(payload)) + payload
    if mode == "partial":
        out.write(reply[:11])
        break
    if mode == "truncated":
        out.write(reply[:-1])
        break
    if mode == "huge":
        reply = struct.pack("<IQ", 0, 2**64 - 1)
    if mode == "errno":
        reply = struct.pack("<IQ", 22, 0)
    out.write(reply[:3])
    out.flush()
    out.write(reply[3:])
    out.flush()
    if op == b"STOP":
        sys.exit(1 if mode == "badstop" else 0)
"""


class Protocol(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        (self.root / "base").mkdir()
        (self.root / "base/1").write_bytes(b"abcdef")
        self.binary = self.root / "peer"
        self.binary.write_text(f"#!{sys.executable} -I\n" + PEER)
        self.binary.chmod(0o700)

    def client(self, mode="ok"):
        (self.root / "mode").write_text(mode)
        return Layer(self.binary, self.root, readonly=mode == "observer")

    def test_frames_and_stop(self):
        with self.client() as c:
            self.assertEqual(c.size(1), 6)
            self.assertEqual(c.read(1, 4, 9), b"ef")
            self.assertEqual(c.write(1, 1, b"XYZ"), 3)
            self.assertEqual(c.read(1, 0, 6), b"aXYZef")
            self.assertIsNone(c.sync())
        c.close()
        self.assertEqual(c.process.returncode, 0)
        self.assertEqual((self.root / "ops").read_bytes(), b"STATREADWRITREADSYNCSTOP")

    def test_boundaries(self):
        with self.client("observer") as c:
            with self.assertRaises(OSError) as blocked:
                c.write(1, 0, b"x")
            self.assertEqual(blocked.exception.errno, errno.EROFS)
            for args in [(0, 0, 1), (1_000_001, 0, 1), (1, -1, 1), (1, 0, MAX_IO + 1)]:
                with self.assertRaises(OSError):
                    c.read(*args)
            self.assertEqual(c.size(1), 6)

    def test_partial_write_reply_is_not_replayed(self):
        with self.client("partial") as c:
            with self.assertRaises(OSError):
                c.write(1, 0, b"x")
            with self.assertRaises(OSError):
                c.write(1, 0, b"x")
            self.assertIsNotNone(c.process.returncode)
        self.assertEqual((self.root / "ops").read_bytes(), b"WRIT")

    def test_bad_replies(self):
        for mode, code in (("truncated", errno.EIO), ("huge", errno.EIO), ("errno", 22)):
            with self.subTest(mode=mode), self.client(mode) as c:
                with self.assertRaises(OSError) as error:
                    c.read(1, 0, 3)
                self.assertEqual(error.exception.errno, code)
                self.assertIsNotNone(c.process.returncode)
        with self.assertRaises(OSError):
            self.client("badstop").close()

    def test_stalled_reply_is_bounded(self):
        with patch("layer_client.TIMEOUT", 0.3), self.client("stall") as c:
            with self.assertRaises(TimeoutError):
                c.sync()
            self.assertIsNotNone(c.process.returncode)

    def test_shared_client_serializes_large_requests(self):
        (self.root / "base/1").write_bytes(bytes(MAX_IO))
        with self.client() as c, ThreadPoolExecutor(4) as pool:
            def exercise(i):
                data = bytes([i]) * (MAX_IO // 4)
                self.assertEqual(c.write(1, i * len(data), data), len(data))
                self.assertEqual(c.read(1, i * len(data), len(data)), data)

            list(pool.map(exercise, range(4)))
            self.assertEqual(c.size(1), MAX_IO)


@unittest.skipUnless(BINARY, "set ASTRA_LAYER_BIN to the native executable")
class Native(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="layer-check-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        base = self.root / "base"
        base.mkdir(mode=0o700)
        self.rng = random.Random(9031)
        self.original = {i: self.rng.randbytes(n) for i, n in
                         ((1, 262165), (2, 65536), (1_000_000, 8193))}
        self.model = {i: bytearray(data) for i, data in self.original.items()}
        for i, data in self.original.items():
            (base / str(i)).write_bytes(data)

    def verify(self, client):
        for i, data in self.model.items():
            self.assertEqual(client.size(i), len(data))
            self.assertEqual(client.read(i, 0, len(data) + 37), data)
            self.assertEqual(client.read(i, len(data), 4096), b"")
            self.assertEqual(client.read(i, 2**64 - 1, 1), b"")

    def crash(self, client):
        client.process.kill()
        self.assertEqual(client.process.wait(timeout=5), -signal.SIGKILL)
        with self.assertRaises(OSError):
            client.close()

    def test_random_mixed_inodes_sync_and_immediate_kill(self):
        rng = self.rng
        for epoch in range(4):
            with Layer(BINARY, self.root) as c:
                self.verify(c)
                for j in range(128):
                    i = rng.choice(tuple(self.model))
                    data = self.model[i]
                    n = rng.choice((1, 4095, 4096, 4097, rng.randint(1, 8192)))
                    at = rng.choice((0, len(data) - n, rng.randrange(len(data) - n + 1)))
                    if rng.random() < 0.65:
                        body = rng.randbytes(n)
                        self.assertEqual(c.write(i, at, body), n)
                        data[at:at+n] = body
                    start = max(0, at - rng.randrange(512))
                    end = at + n + rng.randrange(512)
                    self.assertEqual(c.read(i, start, end - start), data[start:end], (epoch, j))
                c.sync()
                self.crash(c)
            with Layer(BINARY, self.root, readonly=True) as observer:
                self.verify(observer)
        base = self.root / "base"
        self.assertEqual({int(f.name): f.read_bytes() for f in base.iterdir()}, self.original)

    def test_fresh_observer_and_stop_drain(self):
        with Layer(BINARY, self.root) as c:
            for i in self.model:
                data = self.rng.randbytes(4096)
                self.assertEqual(c.write(i, 4096, data), len(data))
                self.model[i][4096:8192] = data
                c.sync()
                with Layer(BINARY, self.root, readonly=True) as observer:
                    self.verify(observer)
            c.write(2, 7, b"stop")
            self.model[2][7:11] = b"stop"
        with Layer(BINARY, self.root, readonly=True) as observer:
            self.verify(observer)

    def test_kill_before_next_barrier_preserves_synced_prefix(self):
        with Layer(BINARY, self.root) as c:
            c.write(1, 0, b"stable")
            c.sync()
            c.write(2, 0, b"pending")
            self.crash(c)
        with Layer(BINARY, self.root) as c:
            self.assertEqual(c.read(1, 0, 6), b"stable")
            self.assertIn(c.read(2, 0, 7), (b"pending", self.original[2][:7]))

    def test_maximum_transfer_and_eof(self):
        path = self.root / "base/3"
        path.write_bytes(bytes(MAX_IO))
        data = self.rng.randbytes(MAX_IO)
        with Layer(BINARY, self.root) as c:
            self.assertEqual(c.write(3, 0, data), MAX_IO)
            self.assertEqual(c.read(3, 0, MAX_IO), data)
            self.assertEqual(c.write(3, MAX_IO, b""), 0)
            c.sync()
        with Layer(BINARY, self.root, readonly=True) as c:
            self.assertEqual(c.read(3, 0, MAX_IO), data)
        self.assertEqual(path.read_bytes(), bytes(MAX_IO))

    def test_overwrite_and_read_back_without_base_payload_access(self):
        path = self.root / "base/1"
        path.chmod(0)
        self.addCleanup(path.chmod, 0o600)
        if os.access(path, os.R_OK):
            self.skipTest("test account can bypass file permissions")
        block = self.rng.randbytes(4096)
        with Layer(BINARY, self.root) as c:
            self.assertEqual(c.write(1, 8192, block), len(block))
            self.assertEqual(c.read(1, 8192, len(block)), block)
            c.sync()
            with Layer(BINARY, self.root, readonly=True) as reader:
                self.assertEqual(reader.read(1, 8192, len(block)), block)

    def test_errors_fail_closed(self):
        for op, code in ((lambda c: c.size(999), errno.ENOENT),
                         (lambda c: c.write(2, 65535, b"xy"), errno.EINVAL)):
            with Layer(BINARY, self.root) as c:
                with self.assertRaises(OSError) as error:
                    op(c)
                self.assertEqual(error.exception.errno, code)
                with self.assertRaises(OSError):
                    c.sync()

    def test_damaged_tail_rejected_without_repair(self):
        wal = self.root / "layer.wal"
        with Layer(BINARY, self.root) as c:
            c.write(1, 0, b"stable")
            c.sync()
            boundary = wal.stat().st_size
            c.write(2, 0, b"more")
            c.sync()
            self.crash(c)
        with Layer(BINARY, self.root, readonly=True) as c:
            self.assertEqual(c.read(2, 0, 4), b"more")
        raw = wal.read_bytes()
        # Losing a whole committed batch can leave a valid earlier prefix.
        # Both that case and a torn final record must fail closed.
        for cut in (len(raw) - 1, boundary):
            for readonly in (True, False):
                with self.subTest(cut=cut, readonly=readonly):
                    wal.write_bytes(raw[:cut])
                    with Layer(BINARY, self.root, readonly=readonly) as c:
                        with self.assertRaises(OSError):
                            c.size(1)
                    self.assertEqual(wal.read_bytes(), raw[:cut])


if __name__ == "__main__":
    unittest.main()
