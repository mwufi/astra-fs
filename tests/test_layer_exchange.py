"""Offline lab repro with ASTRA_LAYER_BIN and ASTRA_PACK_BIN. No production v1 paths."""

import os
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from labs.layer_sync import apply, coordinator, history, publish, safe_replay
from labs.layer_sync.test_publish import BASE, FILES, PREFIX, SIZES, Storage, mirror
from scripts.layer_client import Layer

LAYER = os.getenv("ASTRA_LAYER_BIN")
PACK = os.getenv("ASTRA_PACK_BIN")
FIRST = [(2, 0, b"A"), (10, 2, b"XX")]
SECOND = [(2, 1, b"B"), (10, 3, b"Y")]
ONE = {2: b"A23456789", 10: b"abXXefgh"}
TWO = {2: b"AB3456789", 10: b"abXYefgh"}


@unittest.skipUnless(LAYER and PACK, "set ASTRA_LAYER_BIN and ASTRA_PACK_BIN")
class Exchange(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.parent = Path(tmp.name).resolve()
        self.store = Storage()
        self.a, self.b = self.new("A"), self.new("B")
        for fid in FILES:
            self.assertFalse((self.a / "base" / str(fid)).samefile(self.b / "base" / str(fid)))
        self.receive(self.a, apply.ZERO)
        self.outbox(self.a).initialize()
        self.write(self.a, FIRST)
        self.first = self.outbox(self.a).publish_next()
        self.assertEqual(self.first.sequence, 1)
        self.check(self.a, ONE)

    def new(self, name):
        root = self.parent / name
        (root / "base").mkdir(parents=True, mode=0o700)
        for fid, data in FILES.items():
            (root / "base" / str(fid)).write_bytes(data)
        return root

    def outbox(self, root):
        return coordinator.Coordinator(root, PACK, mirror(self.store))

    def receive(self, root, expected, previous=None):
        return safe_replay.receive(mirror(self.store), LAYER, PACK, root, BASE, SIZES,
                                   previous, expected=expected)

    def write(self, root, edits):
        with Layer(LAYER, root) as local:
            apply.apply_edits(local, edits)

    def check(self, root, expected):
        with Layer(LAYER, root, readonly=True) as observer:
            for fid, body in expected.items():
                self.assertEqual(observer.read(fid, 0, len(body)), body)
                self.assertEqual((root / "base" / str(fid)).read_bytes(), FILES[fid])

    def enroll_b(self):
        at_one = self.receive(self.b, self.first.digest)
        self.check(self.b, ONE)
        enrolled = self.outbox(self.b).initialize(expected=at_one.digest)
        self.assertEqual((enrolled.digest, enrolled.sequence), (self.first.digest, 1))
        return at_one

    def test_same_roots_take_turns_without_replaying_own_edits_or_retargeting_pins(self):
        first = self.first.digest
        saved = history.pin(mirror(self.store), "review", BASE, SIZES, expected=first)
        self.store.calls.clear()
        self.enroll_b()
        self.write(self.b, SECOND)
        second = self.outbox(self.b).publish_next()
        self.assertEqual(second.sequence, 2)
        self.check(self.b, TWO)
        raw = mirror(self.store).fetch(second.digest)
        self.assertEqual(apply.parse_pack(raw, second.digest, BASE, SIZES), (first, 2, SECOND))

        roots = [root / "layer.wal" for root in (self.a, self.b)]
        original = [wal.stat() for wal in roots]
        self.store.calls.clear()
        writes = self.store.writes.copy()
        received = self.outbox(self.a).refresh(LAYER, expected=second.digest)
        self.assertEqual(received, coordinator.Progress(second.digest, 2, roots[0].stat().st_size, False))
        self.assertEqual([call[1] for call in self.store.calls if "/layers/" in call[1]],
                         [PREFIX + "/layers/" + second.digest.hex()])
        self.assertEqual(self.outbox(self.a).publish_next(), received)
        self.assertEqual(self.store.writes, writes)
        self.check(self.a, TWO)

        third_edit = [(2, 2, b"C")]
        self.write(self.a, third_edit)
        third = self.outbox(self.a).publish_next()
        raw = mirror(self.store).fetch(third.digest)
        self.assertEqual(apply.parse_pack(raw, third.digest, BASE, SIZES), (second.digest, 3, third_edit))
        self.assertEqual(self.outbox(self.b).refresh(LAYER, expected=third.digest).sequence, 3)
        for root, wal, prior in zip((self.a, self.b), roots, original):
            self.check(root, {2: b"ABC456789", 10: TWO[10]})
            self.assertTrue(os.path.samestat(wal.stat(), prior))
        writes = self.store.writes.copy()
        self.assertFalse(any("/pins/" in call[1] for call in self.store.calls))

        peer = mirror(self.store)
        self.assertEqual(history.pin(peer, "review", BASE, SIZES, expected=saved), first)
        with self.assertRaises(publish.Conflict):
            history.pin(peer, "review", BASE, SIZES, expected=third.digest)
        snapshot = history.resolve(peer, "review", BASE, SIZES, expected=saved)
        self.assertEqual(snapshot, (first, 1, FIRST))
        pinned = self.new("pinned")
        self.write(pinned, snapshot.edits)
        self.check(pinned, ONE)
        self.assertEqual(peer.load()[0], third.digest)
        self.assertEqual(self.store.writes, writes)

    def test_receiver_can_publish_after_refresh(self):
        self.enroll_b()
        self.write(self.a, SECOND)
        second = self.outbox(self.a).publish_next()
        received = self.outbox(self.b).refresh(LAYER, expected=second.digest)
        self.assertEqual(self.outbox(self.b).refresh(LAYER, expected=second.digest), received)
        self.check(self.b, TWO)
        self.write(self.b, [(2, 2, b"C")])
        third = self.outbox(self.b).publish_next()
        self.assertEqual(third.sequence, 3)
        self.assertEqual(self.outbox(self.a).refresh(LAYER, expected=third.digest).sequence, 3)
        self.check(self.a, {2: b"ABC456789", 10: TWO[10]})

    def test_standalone_replay_cannot_bypass_the_enrolled_cursor(self):
        at_one = self.enroll_b()
        self.write(self.a, SECOND)
        second = self.outbox(self.a).publish_next()
        self.receive(self.b, second.digest, at_one)
        with self.assertRaises(publish.Conflict):
            self.outbox(self.b).refresh(LAYER, expected=second.digest)
        with self.assertRaises(publish.Conflict):
            self.outbox(self.b).publish_next()
        with self.assertRaises(FileExistsError):
            self.outbox(self.b).initialize(expected=second.digest)
        self.check(self.b, TWO)


if __name__ == "__main__":
    unittest.main()
