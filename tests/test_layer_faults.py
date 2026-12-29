"""Independent v1 session and ALOG/02 checks against a disposable base.

Run python3 -IB tests/test_layer_faults.py --bin /path/to/astra-layer [--strict].
Discovery also accepts ASTRA_LAYER_BIN. Strict mode requires a binary. All
observed failures are regressions, including live base and WAL replacement.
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
MAX_IO = 4 << 20
MAX_OFFSET = (1 << 64) - 1
EMPTY_LOG = b"ALOG/02\n" + bytes(32)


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

    def raw(self, data, *, readonly=False, exits=(0,)):
        cmd = [self.binary, self.root]
        if readonly:
            cmd.append("--read-only")
        run = subprocess.run(cmd, input=data, capture_output=True, env={}, timeout=10)
        self.assertIn(run.returncode, exits, run.stderr[:200])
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

    def test_sparse_64mib_and_2gib_writer_and_observer(self):
        small, large = 64 << 20, 2 << 30
        width = 16 << 10
        sizes = {1: small, 2: large}
        rng = random.Random(0x640002)
        # Only materialize three windows. Two share page numbers across files,
        # one crosses 64 MiB and the last ends exactly at the signed 32-bit limit.
        original = {(i, start): rng.randbytes(width) for i, start in
                    ((1, small - width), (2, small - width // 2), (2, large - width))}
        for ident, size in sizes.items():
            with (self.base / str(ident)).open("wb") as stream:
                stream.truncate(size)
                for (i, start), body in original.items():
                    if i == ident:
                        stream.seek(start)
                        stream.write(body)

        def verify(session, expected):
            for i, size in sizes.items():
                self.assertEqual(session.size(i), size)
                self.assertEqual(session.read(i, size, 1), b"")
                self.assertEqual(session.read(i, size - 31, 99), expected[i, size - width][-31:])
                self.assertEqual(session.read(i, size - width - 4096, 4096), bytes(4096))
            for (i, start), body in expected.items():
                self.assertEqual(session.read(i, start, width), body, (i, start))

        model = original.copy()
        with self.open() as writer:
            for _ in range(2):
                previous = model.copy()
                with self.open(True) as pinned:
                    verify(pinned, previous)
                    for (i, start), body in previous.items():
                        changed = bytearray(body)
                        for pos, n in ((4096, 4096), (8190, 9), (8190, 9), (4095, 7), (width - 3, 3)):
                            data = rng.randbytes(n)
                            self.assertEqual(writer.write(i, start + pos, data), n)
                            changed[pos:pos + n] = data
                            self.assertEqual(writer.read(i, start + pos, n), data)
                        model[i, start] = bytes(changed)
                    verify(writer, model)
                    with self.open(True) as before:
                        verify(before, previous)
                    writer.sync()
                    verify(pinned, previous)
                    with self.open(True) as after:
                        verify(after, model)
        with self.open() as resumed:
            verify(resumed, model)
        for (i, start), body in original.items():
            with (self.base / str(i)).open("rb") as stream:
                stream.seek(start)
                self.assertEqual(stream.read(width), body)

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
            self.assertEqual(self.raw(READ + STOP, exits=(1,)), b"")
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
                self.assertEqual(self.raw(pending + tail, exits=(1,)), ACK)
                self.assertEqual(self.wal.read_bytes(), previous)
        self.assertEqual(self.raw(READ + STOP, readonly=True), reply(b"Xbcdef") + ACK)

    def test_bad_requests_consume_only_declared_payload(self):
        bad = [frame(b"READ", 0), frame(b"STAT", 1, 1), frame(b"SYNC", 1),
               frame(b"STOP", 0, 0, 1), frame(b"READ", 1, 0, MAX_IO + 1),
               frame(b"WRIT", 1, MAX_OFFSET, 1) + b"x", frame(b"WRIT", 1000001, 0, len(STOP)) + STOP]
        self.assertEqual(self.raw(b"".join(bad) + READ + STOP),
                         INVALID * len(bad) + reply(b"abcdef") + ACK)
        oversize = frame(b"WRIT", 1, 0, MAX_IO + 1)
        # Reject the write but consume the entire announced body before framing again.
        body = STOP + bytes(MAX_IO + 1 - len(STOP))
        self.assertEqual(self.raw(oversize + body + READ + STOP), INVALID + reply(b"abcdef") + ACK)
        # Across v2 builds EOF while discarding rejected bytes exits 0 or 1.
        # The embedded STOP must never execute, and no success may follow EINVAL.
        self.assertEqual(self.raw(oversize + STOP, exits=(0, 1)), INVALID)
        self.assertEqual(self.raw(frame(b"WRIT", 1, 0, 4) + b"STOP" + READ + STOP, readonly=True),
                         reply(status=errno.EROFS) + reply(b"abcdef") + ACK)
        self.assertEqual(self.wal.read_bytes(), EMPTY_LOG)

    def test_partial_corrupt_and_duplicated_batches_are_never_repaired(self):
        with self.open() as writer:
            writer.write(1, 1, b"X")
            writer.sync()
            cut = self.wal.stat().st_size
            writer.write(1, 2, b"next")
            writer.write(2, 0, b"second")
        good = self.wal.read_bytes()
        # Include loss of an entire final batch. The retained tip must reject
        # even an otherwise valid earlier chain.
        for offset in (0, 1, 7, 9, 39, 40, cut - 1, cut, cut + 1, cut + 63, cut + 64 + 48, len(good) - 1):
            with self.subTest(truncated_at=offset):
                self.refuse(good[:offset])
        for offset in (0, 8, cut - 1, cut + 8, cut + 32, cut + 64, cut + 64 + 48, len(good) - 1):
            with self.subTest(corrupt_at=offset):
                damaged = bytearray(good)
                damaged[offset] ^= 1
                self.refuse(damaged)
        self.refuse(good + good[cut:])
        self.wal.write_bytes(good)
        with self.open(True) as reader:
            self.verify(reader, {1: b"aXnext", 2: b"second"})

    def refuse(self, image):
        self.wal.write_bytes(image)
        for observer in (True, False):
            self.assertEqual(self.raw(READ + STOP, readonly=observer, exits=(1,)), b"")
            self.assertEqual(self.wal.read_bytes(), image)

    def refused_sync(self, writer, image):
        with self.assertRaises(OSError) as error:
            writer.sync()
        self.assertEqual(error.exception.errno, errno.EIO)
        with self.assertRaises(OSError) as closed:
            writer.sync()
        self.assertEqual(closed.exception.errno, errno.EBADF)
        self.assertEqual(self.wal.read_bytes(), image)

    def test_changed_tail_refuses_sync_and_never_retries(self):
        with self.open() as writer:
            writer.write(1, 1, b"X")
            with self.wal.open("ab") as stream:
                stream.write(b"?")
            self.refused_sync(writer, self.wal.read_bytes())

    def test_startup_refuses_linked_wal(self):
        target = self.root / "other"
        target.write_bytes(EMPTY_LOG)
        for link in (os.link, os.symlink):
            link(target, self.wal)
            for observer in (True, False):
                self.assertEqual(self.raw(READ + STOP, readonly=observer, exits=(1,)), b"")
            self.assertEqual(target.read_bytes(), EMPTY_LOG)
            self.wal.unlink()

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
            self.assertEqual(self.raw(READ + STOP, readonly=observer, exits=(1,)), b"")
        self.assertEqual(self.wal.read_bytes(), stable)

    def check_live_read(self, session):
        try:
            body = session.read(1, 0, 6)
        except OSError as exc:
            self.assertIn(exc.errno, (errno.EIO, errno.ESTALE))
            return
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

    def test_stat_and_hot_read_use_the_same_base(self):
        with self.open() as writer:
            writer.write(1, 4, b"XX")
            writer.sync()
            with self.open(True) as reader:
                self.assertEqual(reader.read(1, 4, 2), b"XX")
                self.replace_file(self.base / "1", b"a")
                for name, session in (("writer", writer), ("observer", reader)):
                    with self.subTest(role=name):
                        try:
                            size = session.size(1)
                        except OSError as exc:
                            self.assertIn(exc.errno, (errno.EIO, errno.ESTALE))
                            continue
                        # STAT may retain the old size. It cannot expose the
                        # replacement's EOF while READ serves the original edit.
                        self.assertEqual((size, session.read(1, 4, 2)), (6, b"XX"))

    def test_one_replaced_base_cannot_poison_synced_peer(self):
        with self.open() as writer:
            writer.write(2, 0, b"good")
            writer.sync()
            stable = self.wal.read_bytes()
            writer.write(1, 1, b"X")
            self.replace_file(self.base / "1", b"UVWXYZ")
            self.refused_sync(writer, stable)
        with self.open(True) as reader:
            self.assertEqual(reader.read(2, 0, 6), b"good45")

    def test_sync_cannot_succeed_on_an_unlinked_wal(self):
        with self.open() as writer:
            writer.write(1, 1, b"X")
            old = self.wal.read_bytes()
            saved = self.root / "saved"
            self.wal.rename(saved)
            self.wal.write_bytes(old)
            self.refused_sync(writer, old)
        # The initialization marker binds the log inode. Even an exact copy
        # cannot silently stand in for the original when a client restarts.
        self.refuse(old)
        saved.replace(self.wal)
        with self.open(True) as reader:
            self.verify(reader, self.original)

    def test_in_place_damage_before_sync(self):
        with self.open() as writer:
            writer.write(1, 1, b"X")
            writer.sync()
            writer.write(2, 0, b"new")
            with self.wal.open("r+b", buffering=0) as stream:
                stream.seek(-33, os.SEEK_END)  # Last payload byte before the 32-byte seal.
                self.assertEqual(stream.read(1), b"X")
                stream.seek(-1, os.SEEK_CUR)
                stream.write(b"Y")
                os.fsync(stream.fileno())
            self.refused_sync(writer, self.wal.read_bytes())
        self.assertEqual(self.raw(READ + STOP, readonly=True, exits=(1,)), b"")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bin", default=BINARY)
    parser.add_argument("--strict", action="store_true")
    args, remaining = parser.parse_known_args()
    if args.strict and not args.bin:
        parser.error("strict layer tests require --bin or ASTRA_LAYER_BIN")
    BINARY = args.bin
    unittest.main(argv=[sys.argv[0], *remaining], verbosity=2)
