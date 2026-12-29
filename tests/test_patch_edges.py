"""Byte-exact patch checks on v1 chunks with distinct file and pack offsets."""

import hashlib
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bridges.cloud.origin import Origin, Patch, content_id
from reference.driftfs.cache import Corrupt
from reference.driftfs.layout import FRAME, Packer, key
from reference.driftfs.repo import Repo


class PatchEdges(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = self.root / "store"
        self.origin = Origin(self.store)
        self.addCleanup(self.origin.close)
        repo = self.origin.repo
        base = self.origin.initialize()
        rows = repo.snapshot(base).entries.copy()
        packer = Packer({}, repo.io.put)
        prefix = b"unaligned"
        middle = hashlib.shake_256(b"distinct frames").digest(16 * FRAME + 37)
        tail = b"short tail"
        self.data = prefix + middle + tail
        self.start = len(prefix)
        self.end = self.start + len(middle)
        packer.add(b"other pack data")
        chunks = [packer.add(block) for block in (prefix, middle, tail)]
        packer.flush()
        rows["asset"] = dict(kind="file", mode=0o640, mtime=1, size=len(self.data), chunks=chunks)
        self.base = repo.publish("main", base, rows, {}).id

    def save(self, pin, size, keep, *parts):
        spec = Patch("main", pin, "asset", size, "edit", keep, parts)
        actor = SimpleNamespace(can_write=lambda branch, path: True)
        return self.origin.patch(spec, actor, max_file=4 << 20)

    def test_parts_cross_chunks_frames_and_short_final_frame(self):
        parts = (
            (self.start - 2, b"ABCD"),
            (self.start + FRAME - 1, b"EFG"),
            (self.start + FRAME + 2, b"HI"),
            (self.end - 39, b"J" * 41),
        )
        expected = bytearray(self.data)
        for at, data in parts:
            expected[at : at + len(data)] = data
        size = len(self.data)
        pin, _ = self.save(self.base, size, size, *parts)
        for commit, data in ((self.base, self.data), (pin, expected)):
            with self.subTest(commit=commit):
                view = Repo(self.store).snapshot(commit)
                view.verify()
                destination = self.root / commit
                view.checkout(destination)
                self.assertEqual((destination / "asset").read_bytes(), data)

    def test_truncate_and_regrow_zero_fills_then_consolidates_tiny_appends(self):
        keep = self.start + 4 * FRAME + 7
        size = keep + 11
        pin, _ = self.save(self.base, size, keep, (keep - 2, b"ABCD"), (size - 1, b"!"))
        expected = self.data[: keep - 2] + b"ABCD" + bytes(8) + b"!"
        repo = self.origin.repo
        self.assertEqual(repo.snapshot(pin).read("asset"), expected)
        count = len(repo.snapshot(pin).entry("asset")["chunks"])
        for _ in range(8):
            pin, _ = self.save(pin, size + 1, size, (size, b"+"))
            size += 1
        result = Repo(self.store).snapshot(pin)
        self.assertEqual(result.read("asset"), expected + b"+" * 8)
        self.assertLessEqual(len(result.entry("asset")["chunks"]), count + 1)

    def test_identical_parts_preserve_chunk_identity(self):
        size = len(self.data)
        offsets = (self.start + FRAME - 1, self.start + 7 * FRAME)
        parts = [(at, self.data[at : at + 3]) for at in offsets]
        pin, cost = self.save(self.base, size, size, *parts)
        before = self.origin.repo.snapshot(self.base).entry("asset")
        after = self.origin.repo.snapshot(pin).entry("asset")
        self.assertEqual(after["chunks"], before["chunks"])
        self.assertEqual(content_id(after), content_id(before))
        self.assertEqual(cost["patch_write_bytes"], 0)

    def test_identical_truncate_regrow_in_last_chunk_preserves_identity(self):
        repo = self.origin.repo
        rows = repo.snapshot(self.base).entries
        data = b"x" * FRAME + bytes(3 * FRAME)
        packer = Packer({}, repo.io.put)
        loc = packer.add(data)
        packer.flush()
        rows["asset"] = dict(rows["asset"], chunks=[loc], size=len(data))
        pin = repo.publish("main", self.base, rows, {}).id
        for keep in (FRAME, FRAME + 7):
            pin, cost = self.save(pin, len(data), keep)
            self.assertEqual(cost["patch_write_bytes"], 0)
            self.assertEqual(repo.snapshot(pin).entry("asset")["chunks"], [loc])

    def test_incorrect_touched_frame_digest_rejected_even_when_pack_is_intact(self):
        repo = self.origin.repo
        rows = repo.snapshot(self.base).entries
        frames = rows["asset"]["chunks"][1][5]
        frames[5] = frames[6]
        pin = repo.publish("main", self.base, rows, {}, "bad frame digest").id
        size = len(self.data)
        with self.assertRaises(Corrupt):
            self.save(pin, size, size, (self.start + 5 * FRAME, b"edit"))
        self.assertEqual(repo.head("main")[0], pin)

    def test_warm_cache_cannot_hide_damaged_patch_input(self):
        size = len(self.data)
        at = self.start + 5 * FRAME + 9
        with self.origin.view(self.base) as view:
            self.assertEqual(view.read("asset", at, 1), self.data[at : at + 1])
            view.prefetch()
            _, _, pack, off, _, _ = view.entry("asset")["chunks"][1]
        path = self.store / key("packs", pack)
        raw = path.read_bytes()
        pos = off + 5 * FRAME
        damaged = bytearray(raw)
        damaged[pos] ^= 1
        for fault, value in (("bit flip", damaged), ("short", raw[: pos + 17]), ("missing", None)):
            with self.subTest(fault=fault):
                if value is None:
                    path.unlink()
                else:
                    path.write_bytes(value)
                with self.assertRaises(Corrupt):
                    self.save(self.base, size, size, (at, b"edit"))
                self.assertEqual(self.origin.repo.head("main")[0], self.base)


if __name__ == "__main__":
    unittest.main()
