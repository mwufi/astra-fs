"""Regression budgets for frame writes, sparse reads and selected checkout."""

import hashlib
import os
import subprocess
import sys
import tempfile
import unittest
import zlib
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bridges.cloud.origin import Patch
from reference.driftfs.cache import Corrupt, digest
from reference.driftfs.layout import FRAME, Packer, key
from reference.driftfs.repo import Repo


class PatchRanges(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = self.root / "store"
        self.repo = Repo(self.store)
        self.data = hashlib.shake_256(b"maximum chunk").digest(16 << 20)
        packer = Packer({}, self.repo.io.put)
        loc = packer.add(self.data)
        packer.flush()
        self.file = dict(kind="file", mode=0o644, mtime=0, size=len(self.data), chunks=[loc])
        self.rows = {"": dict(kind="dir", mode=0o755, mtime=0), "asset": self.file}
        self.pin = self.repo._finish("main", None, None, self.rows, "base").id

    def edit(self, *parts, size=None):
        if size is None:
            size = self.file["size"]
        spec = Patch("main", self.pin, "asset", size, "edit", size, parts)
        self.file, cost = spec.rewrite(self.repo, self.file)
        self.rows["asset"] = self.file
        self.pin = self.repo.publish("main", self.pin, self.rows, {}).id
        return cost

    def cold(self):
        view = Repo(self.store, workers=1).snapshot(self.pin)
        _ = view.entries
        view.repo.io.counts.clear()
        return view

    def test_frame_edit_seeks_and_scan(self):
        pos = 96 * FRAME + 333
        payload = b"abcdefghij"
        before = self.pin
        cost = self.edit((pos, payload))
        self.assertEqual(
            cost,
            dict(
                patch_read_bytes=FRAME, patch_write_bytes=FRAME,
                patch_pack_gets=1, patch_pack_puts=1,
            ),
        )
        self.assertEqual(len(self.file["chunks"]), 128)
        page = self.repo.origin("pages", self.repo.snapshot(self.pin).ids[0])
        raw = zlib.decompress(page)
        self.assertLess(len(page), len(zlib.compress(raw, 1)))
        self.assertLess(len(raw), 21 << 10)
        view = self.cold()
        for index, frame in enumerate((1, 44, 102, 0, 1)):
            at = frame * FRAME + 5
            self.assertEqual(view.read("asset", at, 1), self.data[at : at + 1])
            self.assertEqual(view.repo.io.counts["get_bytes"], min(index + 1, 4) * FRAME)

        expected = self.data[:pos] + payload + self.data[pos + len(payload):]
        scan = self.cold()
        self.assertEqual(scan.read("asset"), expected)
        self.assertEqual(scan.repo.io.counts["packs_gets"], 3)
        self.assertEqual(scan.repo.io.counts["get_bytes"], len(expected))
        self.assertEqual(Repo(self.store).snapshot(before).read("asset"), self.data)
        if os.getenv("DRIFT_BIN"):
            cmd = [os.environ["DRIFT_BIN"], "--store", self.store]
            out = self.root / "native"
            for args in (["verify", "--history", self.pin], ["checkout", self.pin, out]):
                subprocess.run(cmd + args, check=True, timeout=60, env={})
            self.assertEqual((out / "asset").read_bytes(), expected)

    def test_crossing_and_repeated_patches_do_not_fragment_further(self):
        cost = self.edit((FRAME - 5, b"abcdefghij"))
        self.assertEqual(
            (cost["patch_read_bytes"], cost["patch_write_bytes"]), (2 * FRAME, 2 * FRAME)
        )
        self.assertEqual((cost["patch_pack_gets"], cost["patch_pack_puts"]), (1, 1))
        for i in range(4):
            cost = self.edit((FRAME + 8, bytes([i])), (30 * FRAME + i, b"x"))
            self.assertEqual(cost["patch_read_bytes"], 2 * FRAME)
            self.assertEqual(cost["patch_pack_gets"], 2)
            self.assertEqual(len(self.file["chunks"]), 128)
        self.cold().verify()

    def test_aligned_truncate_and_sparse_restore_count_only_distinct_frames(self):
        cost = self.edit(size=3 * FRAME)
        self.assertEqual(sum(cost.values()), 0)
        # Duplicate selected locators must not push physical coverage over half.
        copies = dict(self.file, size=90 * FRAME, chunks=self.file["chunks"] * 30)
        rows = dict(self.rows, copies=copies)
        self.pin = self.repo.publish("main", self.pin, rows, {}).id
        view = self.cold()
        dest = self.root / "out"
        view.checkout(dest, only=["asset", "copies"])
        self.assertEqual(view.repo.io.counts["get_bytes"], 3 * FRAME)
        self.assertEqual(view.repo.io.counts["packs_gets"], 1)
        self.assertEqual((dest / "asset").read_bytes(), self.data[:3 * FRAME])
        self.assertEqual((dest / "copies").read_bytes(), self.data[:3 * FRAME] * 30)

    def test_cached_frame_does_not_split_an_overlapping_cold_parent(self):
        self.edit(size=3 * FRAME)
        # A second path uses one larger locator in the same old pack.
        parent = self.data[:4 * FRAME]
        frames = self.file["chunks"]
        hashes = [loc[0] for loc in frames] + [digest(parent[-FRAME:])]
        loc = [digest(parent), len(parent), frames[0][2], 0, len(self.data), hashes]
        self.rows["ancestor"] = dict(self.file, chunks=[loc], size=len(parent))
        self.pin = self.repo.publish("main", self.pin, self.rows, {}).id
        view = self.cold()
        view.read("asset", FRAME + 5, 1)
        view.repo.io.counts.clear()
        dest = self.root / "out"
        view.checkout(dest, only=["ancestor", "asset"])
        self.assertEqual(view.repo.io.counts["get_bytes"], len(parent))
        self.assertEqual(view.repo.io.counts["packs_gets"], 1)
        self.assertEqual((dest / "ancestor").read_bytes(), parent)
        self.assertEqual((dest / "asset").read_bytes(), parent[:3 * FRAME])

    def test_metadata_pressure_preserves_whole_chunk_fallback(self):
        for name, limit in (("PATCH_FRAME_LIMIT", 127), ("MAX_PAGE", 80 << 10)):
            with self.subTest(name=name), patch("bridges.cloud.origin." + name, limit):
                cost = self.edit((2 * FRAME, name.encode()))
                self.assertEqual(cost["patch_read_bytes"], len(self.data))
                self.assertEqual(cost["patch_write_bytes"], len(self.data))
                self.assertEqual(len(self.file["chunks"]), 1)
                self.cold().verify()

    def test_all_frames_touched_preserves_one_locator_and_verifies_both_hash_levels(self):
        parts = [(i * FRAME, b".") for i in range(len(self.data) // FRAME)]
        loc = self.file["chunks"][0]
        with patch.object(self.repo.io, "put", wraps=self.repo.io.put) as put:
            old_hash = loc[5][17]
            loc[5][17] = loc[5][18]
            with self.assertRaises(Corrupt):
                self.edit(*parts)
            self.assertFalse(put.called)
            loc[5][17] = old_hash
        cost = self.edit(*parts)
        self.assertEqual(cost["patch_read_bytes"], len(self.data))
        self.assertEqual(len(self.file["chunks"]), 1)
        self.cold().verify()

    def test_merged_range_checks_second_frame_and_cleans_up(self):
        self.edit(size=3 * FRAME)
        pack = self.file["chunks"][0][2]
        with (self.store / key("packs", pack)).open("r+b") as stream:
            stream.seek(FRAME)
            stream.write(bytes([self.data[FRAME] ^ 1]))
        view = self.cold()
        with self.assertRaises(Corrupt):
            view.read("asset", FRAME - 1, 2)
        self.assertIsNone(view.repo.cache.peek(self.file["chunks"][1][0]))
        dest = self.root / "out"
        with self.assertRaises(Corrupt):
            self.cold().checkout(dest, only=["asset"])
        self.assertFalse(dest.exists())
        with self.assertRaises(Corrupt):
            self.edit((FRAME - 1, b"ab"))


class SmallFileRanges(unittest.TestCase):
    def test_disjoint_reads_never_promote_the_pack(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Repo(tmp)
            packer = Packer({}, repo.io.put)
            rows = {"": dict(kind="dir", mode=0o755, mtime=0)}
            for i in range(1024):
                loc = packer.add(i.to_bytes(4, "little") * 1024)
                rows[str(i)] = dict(kind="file", mode=0o644, mtime=0, size=4096, chunks=[loc])
            packer.flush()
            pin = repo._finish("main", None, None, rows, "small files").id
            view = Repo(tmp).snapshot(pin)
            _ = view.entries
            for i, cost in ((0, 4096), (700, 4096), (123, 4096), (72, 4096), (0, 0)):
                before = view.repo.io.counts["get_bytes"]
                self.assertEqual(view.read(str(i)), i.to_bytes(4, "little") * 1024)
                self.assertEqual(view.repo.io.counts["get_bytes"] - before, cost)


if __name__ == "__main__":
    unittest.main()
