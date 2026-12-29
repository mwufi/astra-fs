"""Synthetic, no-network native checkpoint tests. See checkpoint.md."""

import os
from pathlib import Path
import random
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from labs.layer_sync import apply, checkpoint, history, publish, safe_replay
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
        head = writer.publish(pack(edits=[(2, 0, b"new")], base=manifest.new_base), EMPTY)
        receipt = safe_replay.receive(writer, LAYER, PACK, new, manifest.new_base, SIZES,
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
