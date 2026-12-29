"""Protocol tests with disposable child processes and an optional native layer."""

import errno
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from layer_client import Layer, MAX_IO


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


if __name__ == "__main__":
    unittest.main()
