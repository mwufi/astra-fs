"""Measure selected bytes, verify the chunk cache and exercise checkout cleanup."""

import ctypes
import json
import os
import struct
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BINARY = Path(os.getenv("DRIFT_BIN", ROOT / "drift")).resolve(strict=True)
BLOCK = 4096


class SparseTransfers(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.store = self.root / "store"
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("DRIFT_")}
        self.env["DRIFT_STORE"] = str(self.store)
        self.src = self.root / "src"
        self.src.mkdir()
        self.files = {
            "a": b"A" * BLOCK,
            "b": b"B" * BLOCK,
            "copy": b"A" * BLOCK,
            "middle": b"m" * (8 * BLOCK),
            "z": b"Z" * BLOCK,
        }
        for name, data in self.files.items():
            (self.src / name).write_bytes(data)
        self.pin = self.cli("push", self.src)[0].decode().strip()
        encoded, self.metadata = self.cli("index", self.pin)
        self.loc = {k: v["chunks"][0] for k, v in json.loads(encoded).items() if k}
        self.assertEqual(len({loc[2] for loc in self.loc.values()}), 1)
        self.assertEqual(self.loc["a"], self.loc["copy"])
        self.assertEqual(self.loc["b"][3], BLOCK)
        self.assertEqual(self.loc["z"][3], 10 * BLOCK)
        pack = self.loc["a"][2]
        self.pack = self.store / "packs" / pack[:2] / pack

    def cli(self, *args, status=0):
        p = subprocess.run(
            [BINARY, "--stats", *args], env=self.env, capture_output=True, timeout=30, check=False
        )
        self.assertEqual(p.returncode, status, (args, p.stderr))
        stats = json.loads(p.stderr.splitlines()[-1]) if not status and args[0] != "cache" else None
        return p.stdout, stats

    def extract(self, name, paths, status=0):
        dest = self.root / name
        flags = [flag for path in paths for flag in ("--only", path)]
        _, stats = self.cli("checkout", self.pin, dest, *flags, status=status)
        if status:
            self.assertFalse(dest.exists())
            return
        self.assertEqual(
            {p.name: p.read_bytes() for p in dest.iterdir()},
            {path: self.files[path] for path in paths},
        )
        return stats

    def test_cold_adjacent_gaps_duplicates_and_dense_selection(self):
        for label, names, calls, blocks in [
            ("one", ["a"], 1, 1),
            ("dupe", ["copy", "a", "copy"], 1, 1),
            ("adjacent", ["b", "a", "copy"], 1, 2),
            ("distant", ["a", "z"], 2, 2),
            ("mixed", ["z", "a", "copy", "b"], 2, 3),
            ("dense", ["middle"], 1, 11),
        ]:
            with self.subTest(label=label):
                stats = self.extract(label, names)
                self.assertEqual(stats["gets"] - self.metadata["gets"], calls)
                self.assertEqual(stats["get_bytes"] - self.metadata["get_bytes"], blocks * BLOCK)

    def test_merged_read_reuses_and_repairs_only_verified_chunks(self):
        cache = self.root / "cache"
        self.env["DRIFT_CACHE"] = str(cache)
        self.extract("first", ["a", "b"])
        self.assertFalse(list(cache.rglob(self.loc["a"][2])))
        self.assertEqual(self.extract("warm", ["b", "a"])["gets"], 0)
        cached = next(cache.rglob(self.loc["b"][0]))
        cached.write_bytes(b"?" * BLOCK)
        repaired = self.extract("repair", ["a", "b"])
        self.assertEqual((repaired["gets"], repaired["get_bytes"]), (1, BLOCK))
        self.assertEqual(cached.read_bytes(), self.files["b"])
        self.assertEqual(self.extract("again", ["a", "b", "copy"])["gets"], 0)
        self.cli("prefetch", self.pin, "--only", "a")
        self.assertEqual(self.extract("from-pack", ["z", "a"])["gets"], 0)

    def test_corrupt_cached_pack_falls_back_to_verified_chunks(self):
        cache = self.root / "cache"
        self.env["DRIFT_CACHE"] = str(cache)
        self.extract("initial", ["a", "b"])
        self.cli("prefetch", self.pin, "--only", "a")
        cached = next(cache.rglob(self.loc["a"][2]))
        cached.write_bytes(b"?" * cached.stat().st_size)
        mixed = self.extract("mixed", ["a", "copy", "z"])
        self.assertEqual((mixed["gets"], mixed["get_bytes"]), (1, BLOCK))
        self.pack.unlink()
        data, counters = self.cli("cat", self.pin, "b", "--offset", "11", "--length", "17")
        self.assertEqual((data, counters["gets"]), (b"B" * 17, 0))
        self.assertEqual(self.extract("offline", ["a", "b", "copy", "z"])["gets"], 0)
        next(cache.rglob(self.loc["b"][0])).unlink()
        self.extract("sparse-missing", ["a", "b"], status=1)
        self.extract("dense-missing", ["middle"], status=1)
        self.cli("verify", self.pin, status=1)

    @unittest.skipUnless(sys.platform == "linux", "requires Linux inotify")
    def test_duplicate_span_installed_once(self):
        cache = self.root / "cache"
        self.env["DRIFT_CACHE"] = str(cache)
        self.cli("prefetch", self.pin, "--metadata")
        namespace = next(cache.rglob(self.pin)).parent
        libc = ctypes.CDLL(None, use_errno=True)
        fd = libc.inotify_init1(os.O_NONBLOCK | os.O_CLOEXEC)
        self.assertGreaterEqual(fd, 0, os.strerror(ctypes.get_errno()))
        self.addCleanup(os.close, fd)
        # Watch both sides of each atomic rename so repeat installs stay distinct.
        moved_from, moved_to = 0x40, 0x80
        wd = libc.inotify_add_watch(fd, os.fsencode(namespace), moved_from | moved_to)
        self.assertGreaterEqual(wd, 0, os.strerror(ctypes.get_errno()))
        self.extract("duplicates", ["a", "copy", "b"])
        events = os.read(fd, 16384)
        installed = []
        header = struct.Struct("iIII")
        pos = 0
        while pos < len(events):
            _, mask, _, size = header.unpack_from(events, pos)
            pos += header.size
            if mask & moved_to:
                installed.append(events[pos : pos + size].rstrip(b"\0").decode())
            pos += size
        self.assertCountEqual(installed, [self.loc["a"][0], self.loc["b"][0]])

    def test_bad_second_chunk_never_publishes_a_partial_tree(self):
        self.env["DRIFT_CACHE"] = str(self.root / "cache")
        pack = bytearray(self.pack.read_bytes())
        pack[self.loc["b"][3] + 5] ^= 1
        self.pack.write_bytes(pack)
        self.extract("corrupt", ["a", "b"], status=1)
        self.assertFalse(list((self.root / "cache").rglob(self.loc["b"][0])))
        self.extract("selected-healthy", ["a", "z"])
        self.cli("verify", self.pin, status=1)
        self.pack.write_bytes(pack[:BLOCK])
        self.extract("short", ["b", "z"], status=1)

    def test_explicitly_disabled_cache_and_small_budget(self):
        self.env["DRIFT_CACHE"] = str(self.root / "cache")
        self.env["DRIFT_CACHE_BYTES"] = "0"
        self.extract("initial", ["a", "b"])
        self.assertEqual(
            self.extract("no-cache", ["b", "a"])["get_bytes"],
            self.metadata["get_bytes"] + 2 * BLOCK,
        )
        self.env["DRIFT_CACHE_BYTES"] = str(BLOCK)
        self.extract("limited", ["b", "a"])
        report = json.loads(self.cli("cache")[0])
        self.assertLessEqual(report["bytes"], BLOCK)


if __name__ == "__main__":
    unittest.main()
