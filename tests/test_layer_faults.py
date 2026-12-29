"""Independent v1 range-layer checks against a disposable base.

Run python3 -IB tests/test_layer_faults.py --bin /path/to/astra-layer [--strict].
Discovery also accepts ASTRA_LAYER_BIN. The fault probes deliberately violate
base and WAL immutability. Only exact known symptoms from 385994e + ec4941d
are reported as skips. Strict mode fails on those too.

The v1 log alone cannot distinguish a rollback to an intact batch boundary
from an earlier clean stop. The truncation test separates that case from tears.
"""

import argparse
import errno
import os
import random
import signal
import struct
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

ROOT = Path(__file__).resolve().parents[1]
BINARY = os.getenv("ASTRA_LAYER_BIN") or os.getenv("LAYER_BIN")
STRICT = False
MAX_IO = 4 << 20
MAX_OFFSET = (1 << 64) - 1


def frame(op, ident=0, start=0, size=0):
    return struct.pack("<4sIQQ", op, ident, start, size)


def reply(body=b"", status=0):
    return struct.pack("<IQ", status, len(body)) + body


STOP = frame(b"STOP")
SYNC = frame(b"SYNC")
READ = frame(b"READ", 1, 0, 6)
ACK = reply()
INVALID = reply(status=errno.EINVAL)


class Faults(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not BINARY:
            raise unittest.SkipTest("set ASTRA_LAYER_BIN or supply --bin for native layer tests")
        cls.binary = Path(BINARY).resolve(strict=True)
        sys.path.insert(0, str(ROOT / "scripts"))
        from layer_client import Layer
        cls.client = Layer

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="layer-faults-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.base = self.root / "base"
        self.base.mkdir()
        self.wal = self.root / "layer.wal"
        self.original = {1: b"abcdef", 2: b"012345"}
        self.seed(self.original)

    def seed(self, files):
        for ident, body in files.items():
            (self.base / str(ident)).write_bytes(body)

    def open(self, readonly=False):
        return self.client(self.binary, self.root, readonly=readonly)

    def raw(self, data, *, readonly=False, reject=False):
        cmd = [self.binary, self.root]
        if readonly:
            cmd.append("--read-only")
        run = subprocess.run(cmd, input=data, capture_output=True, env={}, timeout=10)
        if reject:
            self.assertGreater(run.returncode, 0, (run.returncode, run.stderr[:200]))
        else:
            self.assertEqual(run.returncode, 0, run.stderr[:200])
        return run.stdout

    def verify(self, session, model):
        for ident, body in model.items():
            self.assertEqual(session.size(ident), len(body))
            self.assertEqual(session.read(ident, 0, len(body) + 19), body)
            self.assertEqual(session.read(ident, MAX_OFFSET, 1), b"")

    def test_seeded_overlaps_hot_reads_and_replay(self):
        rng = random.Random(0xA57A)
        source = {i: rng.randbytes(n) for i, n in ((1, 131089), (2, 65551), (1000000, 8193))}
        self.seed(source)
        model = {i: bytearray(data) for i, data in source.items()}
        for epoch in range(6):
            with self.open() as writer:
                self.verify(writer, model)
                for step in range(48):
                    if step % 8 == 0:
                        hot = rng.choice(list(model))
                    ident = hot if step % 8 < 4 else rng.choice(list(model))
                    file = model[ident]
                    # Start with a covering write, then patch inside, across
                    # and outside it. Exercise both overlay-only and cold gaps.
                    start, n = ((2048, 4097), (4094, 4), (2047, 33), (6144, 3))[step % 4]
                    if step % 8 >= 4:
                        n = rng.randrange(1, 8193)
                        start = rng.randrange(len(file) - n + 1)
                    data = rng.randbytes(n)
                    self.assertEqual(writer.write(ident, start, data), n)
                    file[start:start + n] = data
                    for pos, size in ((start, n), (2048, 4097), (max(0, start - 7), n + 31)):
                        self.assertEqual(writer.read(ident, pos, size), file[pos:pos + size],
                                         (epoch, step, ident, pos, size))
                    if step == 23:
                        writer.sync()
                        with self.open(True) as reader:
                            self.verify(reader, model)
                # STOP must also commit the second half of each epoch.
        with self.open(True) as reader:
            self.verify(reader, model)
        for ident, body in source.items():
            self.assertEqual((self.base / str(ident)).read_bytes(), body)

    def test_largest_frame_and_rejected_ranges(self):
        data = bytes(range(256)) * (MAX_IO // 256)
        self.seed({1: bytes(MAX_IO)})
        with self.open() as writer:
            self.assertEqual(writer.write(1, 0, data), MAX_IO)
            self.assertEqual(writer.write(1, MAX_IO, b""), 0)
            self.assertEqual(writer.read(1, 0, MAX_IO), data)
            with self.assertRaises(OSError) as exc:
                writer.write(1, 0, data + b"!")
            self.assertEqual(exc.exception.errno, errno.EINVAL)
        with self.open(True) as reader:
            self.assertEqual(reader.read(1, MAX_IO - 3, 20), data[-3:])

    def test_sync_then_kill_discards_only_pending_batch(self):
        with self.open() as writer:
            writer.write(1, 1, b"X")
            writer.write(2, 2, b"Y")
            writer.sync()
            durable = self.wal.read_bytes()
            writer.write(1, 1, b"Z")
            writer.write(2, 0, b"late")
            self.verify(writer, {1: b"aZcdef", 2: b"late45"})
            writer.process.kill()
            self.assertEqual(writer.process.wait(timeout=5), -signal.SIGKILL)
            with self.assertRaises(OSError):
                writer.close()
        self.assertEqual(self.wal.read_bytes(), durable)
        with self.open() as resumed:
            self.verify(resumed, {1: b"aXcdef", 2: b"01Y345"})

    def test_concurrent_commands_and_observer_cut(self):
        size = 65539
        self.seed({1: bytes(size), 2: bytes(size)})
        with self.open() as writer, ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(writer.size(1), size)
            self.assertEqual(self.raw(READ + STOP, reject=True), b"")
            for version in range(1, 9):
                old = bytes([version - 1]) * size
                new = bytes([version]) * size
                with self.open(True) as prior:
                    self.assertEqual(prior.read(1, 0, size), old)
                    staged = [pool.submit(writer.write, i, 0, new) for i in (1, 2)]
                    self.assertEqual([f.result(timeout=10) for f in staged], [size, size])
                    with self.open(True) as before:
                        self.verify(before, {1: old, 2: old})
                    gate = Barrier(2, timeout=5)

                    def observe():
                        gate.wait()
                        with self.open(True) as reader:
                            return tuple(reader.read(i, 0, size) for i in (1, 2))

                    race = pool.submit(observe)
                    gate.wait()
                    writer.sync()
                    left, right = race.result(timeout=10)
                    self.assertEqual(left, right, "observer saw a torn multi-file batch")
                    self.assertTrue(left in (old, new), "unexpected observer generation")
                    self.assertEqual(prior.read(2, 0, size), old)
                with self.open(True) as after:
                    self.verify(after, {1: new, 2: new})

    def test_input_end_and_short_payloads(self):
        stable = frame(b"WRIT", 1, 0, 1) + b"X" + SYNC
        pending = frame(b"WRIT", 1, 1, 1) + b"Y"
        # EOF alone is not a STOP or a durability acknowledgement.
        self.assertEqual(self.raw(stable + pending), ACK * 3)
        previous = self.wal.read_bytes()
        for tail in (READ[:1], READ[:-1], frame(b"WRIT", 2, 0, 5), frame(b"WRIT", 2, 0, 5) + b"1234"):
            with self.subTest(tail=tail):
                self.assertEqual(self.raw(pending + tail, reject=True), ACK)
                self.assertEqual(self.wal.read_bytes(), previous)
        self.assertEqual(self.raw(READ + STOP, readonly=True), reply(b"Xbcdef") + ACK)

    def test_bad_requests_consume_only_declared_payload(self):
        bad = [frame(b"READ", 0), frame(b"STAT", 1, 1), frame(b"SYNC", 1),
               frame(b"STOP", 0, 0, 1), frame(b"READ", 1, 0, MAX_IO + 1),
               frame(b"WRIT", 1, MAX_OFFSET, 1) + b"x", frame(b"WRIT", 1000001, 0, len(STOP)) + STOP]
        self.assertEqual(self.raw(b"".join(bad) + READ + STOP),
                         INVALID * len(bad) + reply(b"abcdef") + ACK)
        self.assertEqual(self.raw(frame(b"WRIT", 1, 0, MAX_IO + 1) + STOP), INVALID)
        self.assertEqual(self.raw(frame(b"WRIT", 1, 0, 4) + b"STOP" + READ + STOP, readonly=True),
                         reply(status=errno.EROFS) + reply(b"abcdef") + ACK)
        self.assertEqual(self.wal.read_bytes(), b"ALOG/01\n")

    def test_partial_corrupt_and_duplicated_batches_are_never_repaired(self):
        with self.open() as writer:
            writer.write(1, 1, b"X")
            writer.sync()
            cut = self.wal.stat().st_size
            writer.write(1, 2, b"next")
            writer.write(2, 0, b"second")
        good = self.wal.read_bytes()
        for offset in (0, 1, 7, 9, cut - 1, cut + 1, cut + 63, cut + 64 + 48, len(good) - 1):
            with self.subTest(truncated_at=offset):
                self.refuse(good[:offset])
        for offset in (0, 8, cut - 1, cut + 8, cut + 32, cut + 64, cut + 64 + 48, len(good) - 1):
            with self.subTest(corrupt_at=offset):
                damaged = bytearray(good)
                damaged[offset] ^= 1
                self.refuse(damaged)
        self.refuse(good + good[cut:])
        # A complete earlier prefix is itself a valid log without an external watermark.
        self.wal.write_bytes(good[:cut])
        with self.open(True) as reader:
            self.verify(reader, {1: b"aXcdef", 2: b"012345"})

    def refuse(self, image):
        self.wal.write_bytes(image)
        for observer in (True, False):
            self.assertEqual(self.raw(READ + STOP, readonly=observer, reject=True), b"")
            self.assertEqual(self.wal.read_bytes(), image)

    def test_changed_tail_refuses_sync_and_never_retries(self):
        with self.open() as writer:
            writer.write(1, 1, b"X")
            with self.wal.open("ab") as stream:
                stream.write(b"?")
            damaged = self.wal.read_bytes()
            with self.assertRaises(OSError) as error:
                writer.sync()
            self.assertEqual(error.exception.errno, errno.EIO)
            with self.assertRaises(OSError) as closed:
                writer.sync()
            self.assertEqual(closed.exception.errno, errno.EBADF)
        self.assertEqual(self.wal.read_bytes(), damaged)

    def test_startup_refuses_linked_wal(self):
        image = b"ALOG/01\n"
        target = self.root / "other"
        target.write_bytes(image)
        for link in (os.link, os.symlink):
            link(target, self.wal)
            for observer in (True, False):
                self.assertEqual(self.raw(READ + STOP, readonly=observer, reject=True), b"")
            self.assertEqual(target.read_bytes(), image)
            self.wal.unlink()

    def gap(self, reason):
        if STRICT:
            self.fail(reason)
        self.skipTest("reproduced gap: " + reason)

    def replace_file(self, path, body):
        other = self.root / "replacement"
        other.write_bytes(body)
        other.replace(path)

    def test_replaced_base_refused_on_cold_replay(self):
        with self.open() as writer:
            writer.write(1, 1, b"X")
        stable = self.wal.read_bytes()
        self.replace_file(self.base / "1", b"UVWXYZ")
        for observer in (True, False):
            self.assertEqual(self.raw(READ + STOP, readonly=observer, reject=True), b"")
        self.assertEqual(self.wal.read_bytes(), stable)

    def check_live_read(self, session):
        try:
            body = session.read(1, 0, 6)
        except OSError as exc:
            self.assertIn(exc.errno, (errno.EIO, errno.ESTALE))
            return
        if body == b"UXWXYZ":
            self.gap("overlay X was spliced into a different base inode (UXWXYZ)")
        self.assertEqual(body, b"aXcdef")

    def test_writer_rejects_mixed_base_read(self):
        with self.open() as writer:
            writer.write(1, 1, b"X")
            self.replace_file(self.base / "1", b"UVWXYZ")
            self.check_live_read(writer)

    def test_reader_rejects_mixed_base_read(self):
        with self.open() as writer:
            writer.write(1, 1, b"X")
        with self.open(True) as reader:
            self.assertEqual(reader.read(1, 0, 6), b"aXcdef")
            self.replace_file(self.base / "1", b"UVWXYZ")
            self.check_live_read(reader)

    def test_live_parent_replacement_cannot_redirect_base_reads(self):
        with self.open() as writer:
            writer.write(1, 1, b"X")
            self.base.rename(self.root / "original")
            (self.root / "other").mkdir()
            (self.root / "other/1").write_bytes(b"UVWXYZ")
            self.base.symlink_to("other", target_is_directory=True)
            self.check_live_read(writer)

    def test_one_replaced_base_cannot_poison_synced_peer(self):
        with self.open() as writer:
            writer.write(2, 0, b"good")
            writer.sync()
            stable = self.wal.read_bytes()
            writer.write(1, 1, b"X")
            self.replace_file(self.base / "1", b"UVWXYZ")
            try:
                writer.sync()
            except OSError as exc:
                self.assertIn(exc.errno, (errno.EIO, errno.ESTALE))
                self.assertEqual(self.wal.read_bytes(), stable)
        try:
            with self.open(True) as reader:
                self.assertEqual(reader.read(2, 0, 6), b"good45")
        except OSError as exc:
            self.assertIn(exc.errno, (errno.EIO, errno.EPIPE))
            current = self.wal.read_bytes()
            if current.startswith(stable) and len(current) > len(stable):
                self.assertEqual(self.raw(READ + STOP, readonly=True, reject=True), b"")
                self.gap("SYNC acknowledged an unreplayable batch and blocked the earlier good inode")
            raise

    def test_sync_cannot_succeed_on_an_unlinked_wal(self):
        with self.open() as writer:
            writer.write(1, 1, b"X")
            old = self.wal.read_bytes()
            self.replace_file(self.wal, old)
            try:
                writer.sync()
            except OSError as exc:
                self.assertIn(exc.errno, (errno.EIO, errno.ESTALE))
                self.assertEqual(self.wal.read_bytes(), old)
                return
        with self.open(True) as reader:
            seen = reader.read(1, 0, 6)
            if seen == b"abcdef" and self.wal.read_bytes() == old:
                self.gap("SYNC and STOP succeeded on a detached WAL but fresh READ lost X")
            self.assertEqual(seen, b"aXcdef")

    def test_in_place_damage_before_sync(self):
        with self.open() as writer:
            writer.write(1, 1, b"X")
            writer.sync()
            with self.wal.open("r+b", buffering=0) as stream:
                stream.seek(-33, os.SEEK_END)  # Last payload byte before the 32-byte seal.
                self.assertEqual(stream.read(1), b"X")
                stream.seek(-1, os.SEEK_CUR)
                stream.write(b"Y")
                os.fsync(stream.fileno())
            damaged = self.wal.read_bytes()
            try:
                writer.write(2, 0, b"new")
                writer.sync()
            except OSError as exc:
                self.assertIn(exc.errno, (errno.EIO, errno.ESTALE))
                self.assertEqual(self.wal.read_bytes(), damaged)
                return
        current = self.wal.read_bytes()
        if current.startswith(damaged) and len(current) > len(damaged):
            self.assertEqual(self.raw(READ + STOP, readonly=True, reject=True), b"")
            self.gap("SYNC appended to an in-place damaged batch and fresh replay failed")
        with self.open(True) as reader:
            self.verify(reader, {1: b"aXcdef", 2: b"new345"})


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bin", default=BINARY)
    parser.add_argument("--strict", action="store_true")
    args, remaining = parser.parse_known_args()
    if args.strict and not args.bin:
        parser.error("strict layer tests require --bin or ASTRA_LAYER_BIN")
    BINARY, STRICT = args.bin, args.strict
    unittest.main(argv=[sys.argv[0], *remaining], verbosity=2)
