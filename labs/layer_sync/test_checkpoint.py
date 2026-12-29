"""Synthetic, no-network native checkpoint tests. See checkpoint.md."""

import errno
from hashlib import sha256
import os
from pathlib import Path
import random
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from labs.layer_sync import apply, checkpoint, coordinator, history, publish, safe_replay
from labs.layer_sync.test_publish import BUCKET, EMPTY, PREFIX, REF, Storage, fingerprint, key, pack
from scripts.layer_client import Layer

LAYER = os.getenv("ASTRA_LAYER_BIN")
PACK = os.getenv("ASTRA_PACK_BIN")
FILES = {2: bytes(16384), 10: b"x" * 30000, 17: b"unchanged", 23: b""}
BASE = fingerprint(FILES)
SIZES = {i: len(data) for i, data in FILES.items()}


def fixture():
    store, head, rng = Storage(), EMPTY, random.Random(712)
    writer = publish.Mirror(store, BUCKET, PREFIX, base=BASE, sizes=SIZES)
    state, snapshots, keys = FILES.copy(), {}, []
    for seq in range(1, 33):
        ident = 2 if seq % 2 else 10
        old = state[ident]
        offset = rng.randrange(len(old) - 4096 + 1)
        data = rng.randbytes(4096)
        raw = pack(head, seq, [(ident, offset, data)], BASE)
        head = writer.publish(raw, head)
        keys.append(key(raw))
        state[ident] = old[:offset] + data + old[offset + len(data):]
        if seq in (7, 32):
            history.pin(writer, f"p{seq}", BASE, SIZES, expected=head[0])
            snapshots[seq] = head[0], state.copy()
    return store, writer, head, snapshots, keys


def create(writer, path, digest):
    return checkpoint.create(writer, LAYER, PACK, path / "source", path / "result",
                             BASE, SIZES, expected=digest)


def crash(path, point):
    _, writer, head, _, _ = fixture()
    rename = os.rename

    def terminate(*args):
        if point == "renamed":
            rename(*args)
        os._exit(73)

    with patch.object(os, "fsync" if point == "partial" else "rename", terminate):
        create(writer, path, head[0])


@unittest.skipUnless(LAYER and PACK, "set ASTRA_LAYER_BIN and ASTRA_PACK_BIN")
class Checkpoint(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name).resolve()
        self.source, self.result = self.path / "source", self.path / "result"
        (self.source / "base").mkdir(parents=True)
        for ident, data in FILES.items():
            (self.source / "base" / str(ident)).write_bytes(data)
        self.store, self.writer, self.head, self.snapshots, self.keys = fixture()
        peer = publish.Mirror(self.store, BUCKET, PREFIX)
        self.receipt = safe_replay.receive(peer, LAYER, PACK, self.source, BASE, SIZES,
                                           expected=self.head[0])
        self.assertEqual(self.receipt.records, 32)

    def build(self):
        return create(self.writer, self.path, self.head[0])

    def prepared(self):
        # Independent oracle from the trusted old receipt and fixture bytes.
        raw = struct.pack("<8s32s32sQ32s", b"ACKPT01\n", BASE, self.receipt.digest,
                          self.receipt.sequence, fingerprint(self.snapshots[32][1]))
        return sha256(raw).digest()

    def check(self, root, expected):
        with Layer(LAYER, root, readonly=True) as reader:
            for ident, data in expected.items():
                self.assertEqual(reader.size(ident), len(data))
                self.assertEqual(reader.read(ident, 0, len(data)), data)

    def test_compact_verified_image_keeps_both_pins_and_starts_independent_chain(self):
        objects = self.store.objects.copy()
        original = (self.source / "layer.wal").read_bytes()
        self.store.calls.clear()
        with patch.object(checkpoint, "MAX_IO", 4093):  # Split edits across reads.
            manifest = self.build()
        self.assertEqual(self.store.calls, [("GET", k) for k in [REF, *reversed(self.keys), REF]])
        image = self.snapshots[32][1]
        self.assertEqual(manifest, (BASE, self.head[0], 32, fingerprint(image)))
        self.assertEqual(len((self.result / "checkpoint").read_bytes()), 112)
        self.assertEqual(set(os.listdir(self.result)), {"checkpoint", "base"})
        self.assertEqual(self.store.objects, objects)
        self.assertEqual((self.source / "layer.wal").read_bytes(), original)
        self.check(self.result, image)

        # A fresh generation needs only this verified base and its own new head.
        new = self.path / "new"
        shutil.copytree(self.result / "base", new / "base")
        next_store = Storage()
        writer = publish.Mirror(next_store, BUCKET, PREFIX, base=manifest.new_base, sizes=SIZES)
        peer = publish.Mirror(next_store, BUCKET, PREFIX)
        zero = safe_replay.receive(peer, LAYER, PACK, new, manifest.new_base, SIZES, expected=apply.ZERO)
        self.assertEqual(zero, safe_replay.Receipt(apply.ZERO, 0, manifest.new_base, apply.ZERO, 0))
        self.assertEqual((new / "layer.wal").read_bytes(), b"ALOG/02\n" + apply.ZERO)
        self.assertEqual(next_store.calls, [("GET", REF)])
        self.check(new, image)
        with self.assertRaises(ValueError):
            safe_replay.receive(peer, LAYER, PACK, new, manifest.new_base, SIZES, self.receipt)
        head = writer.publish(pack(edits=[(2, 0, b"new")], base=manifest.new_base), EMPTY)
        receipt = safe_replay.receive(peer, LAYER, PACK, new, manifest.new_base, SIZES, zero,
                                     expected=head[0])
        self.assertEqual((receipt.sequence, receipt.records), (1, 1))
        self.check(new, {**image, 2: b"new" + image[2][3:]})
        self.assertEqual(checkpoint.verify(PACK, self.result, expected=manifest.digest), manifest)

        for seq, (digest, expected) in self.snapshots.items():
            pinned = history.resolve(self.writer, f"p{seq}", BASE, SIZES, expected=digest)
            old = self.path / f"old-{seq}"
            shutil.copytree(self.source / "base", old / "base")
            with Layer(LAYER, old) as reader:
                apply.apply_edits(reader, pinned.edits)
            self.check(old, expected)
        self.assertEqual(self.store.objects, objects)

    def test_bad_parent_and_incorrect_local_state_cannot_publish(self):
        parent = self.keys[11]
        raw, tag = self.store.objects[parent]
        self.store.objects[parent] = (raw[:-1], tag)
        with self.assertRaises(ValueError):
            self.build()
        self.assertFalse(self.result.exists())
        self.store.objects[parent] = (raw, tag)
        with Layer(LAYER, self.source) as writer:
            writer.write(10, 0, b"unpublished")
        with self.assertRaises(ValueError):
            self.build()
        self.assertFalse(self.result.exists())

    def test_head_change_during_build_and_stale_retry(self):
        load = self.writer.load
        rival = publish.Mirror(self.store, BUCKET, PREFIX, base=BASE, sizes=SIZES)
        calls = 0

        def advance():
            nonlocal calls
            calls += 1
            if calls == 2:
                rival.publish(pack(self.head, 33, [(10, 0, b"next")], BASE), self.head)
            return load()

        with patch.object(self.writer, "load", advance), self.assertRaises(publish.Conflict):
            self.build()
        self.assertFalse(self.result.exists())
        with self.assertRaises(publish.Conflict):
            self.build()
        self.assertFalse(self.result.exists())

    def test_peer_advances_after_final_check_without_retargeting_checkpoint(self):
        peer = self.path / "peer"
        shutil.copytree(self.source / "base", peer / "base")
        other = publish.Mirror(self.store, BUCKET, PREFIX, base=BASE, sizes=SIZES)
        safe_replay.receive(other, LAYER, PACK, peer, BASE, SIZES, expected=self.head[0])
        outbox = coordinator.Coordinator(peer, PACK, other)
        outbox.initialize(expected=self.head[0])
        with Layer(LAYER, peer) as local:
            local.write(17, 0, b"new")
            local.sync()

        old = self.store.objects.copy()
        self.store.writes.clear()
        rename = os.rename

        def advance_then_install(stage, target):
            self.assertEqual(outbox.publish_next().sequence, 33)
            rename(stage, target)

        with patch.object(os, "rename", advance_then_install):
            manifest = self.build()
        self.assertEqual(manifest.digest, self.prepared())
        self.assertEqual(checkpoint.verify(PACK, self.result, expected=self.prepared()), manifest)
        self.check(self.result, self.snapshots[32][1])
        latest = other.load()
        self.assertEqual(self.store.writes, [f"{PREFIX}/layers/{latest[0].hex()}", REF])
        for name, obj in old.items():
            if name != REF:
                self.assertEqual(self.store.objects[name], obj)
        # The original generation still accepts its old receipt and both pins.
        advanced = safe_replay.receive(self.writer, LAYER, PACK, self.source, BASE, SIZES,
                                       self.receipt, expected=latest[0])
        self.assertEqual((advanced.digest, advanced.sequence), (latest[0], 33))
        self.check(self.source, {**self.snapshots[32][1], 17: b"new" + FILES[17][3:]})
        for seq, (digest, _) in self.snapshots.items():
            self.assertEqual(history.resolve(other, f"p{seq}", BASE, SIZES, expected=digest).sequence, seq)
        self.assertEqual(self.writer.load(), latest)

    def test_failed_install_cannot_certify_a_prepared_directory(self):
        old = self.store.objects.copy()
        proof = self.prepared()
        with patch.object(os, "rename", side_effect=OSError(errno.EIO, "rename")), self.assertRaises(OSError):
            self.build()
        self.assertFalse(self.result.exists())
        stage, = self.path.glob(".building-*")
        self.assertEqual(sha256((stage / "checkpoint").read_bytes()).digest(), proof)
        for path in (stage, stage / "base" / ".."):
            with self.assertRaisesRegex(ValueError, "staging"):
                checkpoint.verify(PACK, path, expected=proof)
            with self.assertRaisesRegex(ValueError, "staging"):
                checkpoint.create(self.writer, LAYER, PACK, self.source, path, BASE, SIZES,
                                  expected=self.head[0])
        self.assertEqual(self.build().digest, proof)
        self.assertFalse(self.result.samefile(stage))
        self.assertEqual(self.store.objects, old)

    def test_failed_parent_sync_needs_an_exact_retry_and_separate_manifest_digest(self):
        old = self.store.objects.copy()
        proof = self.prepared()
        fsync = os.fsync

        def fail_parent(fd):
            if os.path.samestat(os.fstat(fd), self.path.stat()):
                raise OSError(errno.EIO, "parent barrier")
            fsync(fd)

        with patch.object(os, "fsync", fail_parent), self.assertRaisesRegex(OSError, "parent barrier"):
            self.build()
        installed = self.result.stat()
        for wrong in (self.receipt.digest, self.receipt.seal, self.receipt.base):
            with self.assertRaisesRegex(ValueError, "digest"):
                checkpoint.verify(PACK, self.result, expected=wrong)
        manifest = self.build()
        self.assertEqual(checkpoint.verify(PACK, self.result, expected=proof), manifest)
        self.assertTrue(os.path.samestat(self.result.stat(), installed))
        self.assertEqual(self.store.objects, old)

    def test_private_source_and_destination_are_never_reused_as_staging(self):
        with self.assertRaises(ValueError):
            checkpoint.create(self.writer, LAYER, PACK, self.source, self.source / "nested",
                              BASE, SIZES, expected=self.head[0])
        with Layer(LAYER, self.source) as writer:
            writer.sync()
            with self.assertRaises(BlockingIOError):
                self.build()
        self.result.mkdir()
        inode = self.result.stat().st_ino
        with self.assertRaises(ValueError):
            self.build()
        self.assertEqual(self.result.stat().st_ino, inode)
        self.assertEqual(os.listdir(self.result), [])

    def test_process_exit_before_and_after_install(self):
        for point in ("partial", "prepared", "renamed"):
            with self.subTest(point=point):
                result = subprocess.run([sys.executable, "-IB", __file__, point, self.path],
                                        env={"ASTRA_LAYER_BIN": LAYER, "ASTRA_PACK_BIN": PACK},
                                        timeout=30, capture_output=True)
                self.assertEqual(result.returncode, 73, result.stderr)
                self.assertEqual(self.result.exists(), point == "renamed")
        self.check(self.result, self.snapshots[32][1])
        inode = self.result.stat().st_ino
        manifest = self.build()
        self.assertEqual(self.build(), manifest)
        self.assertEqual(self.result.stat().st_ino, inode)

    def test_damaged_checkpoint_is_never_accepted_or_replaced(self):
        manifest = self.build()
        target = self.result / "base/17"
        target.write_bytes(b"different")
        with self.assertRaises(ValueError):
            checkpoint.verify(PACK, self.result, expected=manifest.digest)
        with self.assertRaises(ValueError):
            self.build()
        self.assertEqual(target.read_bytes(), b"different")
        marker = self.result / "checkpoint"
        marker.write_bytes(marker.read_bytes()[:-1])
        with self.assertRaises(ValueError):
            checkpoint.verify(PACK, self.result, expected=manifest.digest)


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] in ("partial", "prepared", "renamed"):
        crash(Path(sys.argv[2]), sys.argv[1])
    else:
        unittest.main()
