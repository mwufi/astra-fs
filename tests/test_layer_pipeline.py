"""The v1 protocol still uses one STAT and one checked reply per inode."""

import errno
import os
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import layer_client as client
import layer_mount as mount
from layer_group import GroupLayer

BINARY = os.getenv("ASTRA_LAYER_BIN")

# This peer waits for a whole request window before responding. A sequence of
# independent round trips cannot satisfy it. The final request is always STOP.
PEER = r"""
import struct, sys, time
from pathlib import Path

root = Path(sys.argv[1])
mode, width, total = (root / "mode").read_text().split()
width, total = int(width), int(total)
inp, out = sys.stdin.buffer, sys.stdout.buffer
for first in range(0, total, width):
    packet = inp.read(24 * min(total - first, width))
    with (root / "packets").open("ab") as f:
        f.write(packet)
    for i, (op, ident, offset, size) in enumerate(struct.iter_unpack("<4sIQQ", packet)):
        assert op == b"STAT" and not (offset or size)
        frame = struct.pack("<IQQ", 0, 8, ident * 2)
        if first == 0 and i == 1:
            if mode == "short":
                out.write(frame[:-1])
                sys.exit(0)
            if mode == "stall":
                time.sleep(15)
            if mode == "size":
                frame = struct.pack("<IQ", 0, 2**64 - 1)
            if mode == "status":
                frame = struct.pack("<IQ", 9999, 0)
            if mode == "error":
                frame = struct.pack("<IQ", 2, 0)
        for part in (frame[:7], frame[7:14], frame[14:]):
            out.write(part)
            out.flush()
assert inp.read(24) == struct.pack("<4sIQQ", b"STOP", 0, 0, 0)
out.write(bytes(12))
"""


class Case(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()

    def error(self, code, func, *args, **kwargs):
        with self.assertRaises(OSError) as exc:
            func(*args, **kwargs)
        self.assertEqual(exc.exception.errno, code)


class Protocol(Case):
    def peer(self, mode, total):
        exe = self.root / "peer"
        exe.write_text(f"#!{sys.executable} -I\n" + PEER)
        exe.chmod(0o700)
        (self.root / "mode").write_text(f"{mode} {client.STAT_WINDOW} {total}")
        return client.Layer(exe, self.root)

    def test_multiple_windows_order_duplicates_and_shared_deadline(self):
        ids = [client.MAX_IDENT, 1, 1] * client.STAT_WINDOW + [19]
        writes, deadlines = [], set()
        send = client._transfer

        def record(pipe, data, reading, deadline):
            if not reading:
                writes.append(bytes(data))
            deadlines.add(deadline)
            return send(pipe, data, reading, deadline)

        with self.peer("ok", len(ids)) as layer:
            with patch.object(client, "_transfer", record):
                self.assertEqual(layer.sizes(iter(ids)), [2 * i for i in ids])
        self.assertEqual(len(deadlines), 1)
        self.assertEqual(len(writes), 4)
        self.assertLessEqual(max(map(len, writes)), client.select.PIPE_BUF)
        frames = b"".join(client.REQUEST.pack(b"STAT", i, 0, 0) for i in ids)
        self.assertEqual(b"".join(writes), frames)
        self.assertEqual((self.root / "packets").read_bytes(), frames)

    def test_invalid_late_id_never_sends_an_earlier_window(self):
        with self.peer("ok", 1) as layer:
            self.assertEqual(layer.sizes([]), [])
            for bad in (0, client.MAX_IDENT + 1, 1.5, None):
                self.error(errno.EINVAL, layer.sizes, [1] * client.STAT_WINDOW + [bad])
            with patch.object(client, "MAX_IDENT", 2):
                self.error(errno.EINVAL, layer.sizes, [1, 1, 1])
            self.assertFalse((self.root / "packets").exists())
            self.assertEqual(layer.sizes([6]), [12])
        self.error(errno.EBADF, layer.sizes, [])
        self.error(errno.EBADF, layer.sizes, [1, 2])

    def test_errored_middle_frame_poisons_stream_without_retry(self):
        count = 2 * client.STAT_WINDOW
        for mode, code in (("short", errno.EIO), ("size", errno.EIO), ("status", errno.EIO),
                           ("error", errno.ENOENT), ("stall", errno.ETIMEDOUT)):
            (self.root / "packets").unlink(missing_ok=True)
            with self.subTest(mode=mode), self.peer(mode, count) as layer, patch.object(client, "TIMEOUT", 0.5):
                self.error(code, layer.sizes, [1] * count)
                self.error(errno.EBADF, layer.size, 1)
                self.assertIsNotNone(layer.process.returncode)
                self.assertEqual((self.root / "packets").stat().st_size, 24 * client.STAT_WINDOW)

    def test_mount_adapter_rejects_size_or_count_mismatch(self):
        files = {1: self.root.stat(), 2: self.root.stat()}
        for answer in ([], [1], [0, 1], [0, 1, 2], None):
            with patch.object(client.Layer, "sizes", return_value=answer):
                self.error(errno.EIO, mount.Operations, client.Layer, files, pipeline_stat=True)

    def test_launcher_is_opt_in(self):
        flags = ["--bin", "x", "--root", "y", "--mountpoint", "z"]
        for enabled in (False, True):
            with patch.object(mount, "run"):
                mount.main(flags + (["--pipeline-stat", "--group-sync"] if enabled else []))
                self.assertEqual(mount.run.call_args.args[0].pipeline_stat, enabled)


@unittest.skipUnless(BINARY, "set ASTRA_LAYER_BIN for the native writer")
class Native(Case):
    def setUp(self):
        super().setUp()
        self.base = self.root / "base"
        self.base.mkdir()
        self.ids = [i + 1 for i in range(2 * client.STAT_WINDOW + 1)] + [client.MAX_IDENT]
        for i in self.ids:
            (self.base / str(i)).write_bytes(bytes(i % 253 + 1))

    def test_grouped_writer_and_readonly_observer(self):
        files = mount.register(self.root)
        with GroupLayer(BINARY, self.root) as layer:
            self.assertEqual(layer.sizes(self.ids[::-1]), [files[i].st_size for i in self.ids[::-1]])
            ops = mount.Operations(layer, files, pipeline_stat=True)
            h = ops.open("/volume", os.O_RDWR)
            self.assertEqual(ops.write(None, b"ok", 0, h), 2)
            ops.fsync(None, 0, h)
            ops.release(None, h)
            with client.Layer(BINARY, self.root, readonly=True) as reader:
                copy = mount.Operations(reader, files, True, pipeline_stat=True)
                self.assertEqual((copy.names, copy.sizes), (ops.names, ops.sizes))
                self.assertEqual(copy.times, {i: f.st_mtime_ns for i, f in files.items()})
                self.assertEqual(reader.read(1, 0, 2), b"ok")

    def test_native_missing_id_ends_session(self):
        with client.Layer(BINARY, self.root) as layer:
            self.error(errno.ENOENT, layer.sizes, [1, 990_000, 2])
            self.error(errno.EBADF, layer.sync)

    def test_changed_size_since_registration_or_replaced_pinned_inode(self):
        files = mount.register(self.root)
        path = self.base / "2"
        path.write_bytes(b"changed")
        with client.Layer(BINARY, self.root) as layer:
            self.error(errno.EIO, mount.Operations, layer, files, pipeline_stat=True)
        with client.Layer(BINARY, self.root) as layer:
            mount.Operations(layer, mount.register(self.root), pipeline_stat=True)
            replacement = self.root / "other"
            replacement.write_bytes(path.read_bytes())
            replacement.replace(path)
            self.error(errno.EIO, layer.write, 2, 0, b"X")

    def test_one_lock_covers_all_windows(self):
        active, proceed, queued = threading.Event(), threading.Event(), threading.Event()
        transfer = client._transfer

        def hold(pipe, data, reading, deadline):
            if not reading and not active.is_set():
                active.set()
                self.assertTrue(proceed.wait(10))
            return transfer(pipe, data, reading, deadline)

        with client.Layer(BINARY, self.root) as layer, ThreadPoolExecutor(2) as pool:
            def later():
                queued.set()
                return layer.read(1, 0, 2)

            with patch.object(client, "_transfer", hold):
                try:
                    first = pool.submit(layer.sizes, self.ids)
                    self.assertTrue(active.wait(10))
                    second = pool.submit(later)
                    self.assertTrue(queued.wait(10))
                    self.assertFalse(second.done())
                finally:
                    proceed.set()
                self.assertEqual(first.result(10), [i % 253 + 1 for i in self.ids])
                self.assertEqual(second.result(10), bytes(2))


if __name__ == "__main__":
    unittest.main()
