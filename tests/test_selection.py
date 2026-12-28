"""Sparse checkout and prefetch against deliberately placed v1 page boundaries."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
import zlib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "reference"))
from driftfs.cache import digest
from driftfs.layout import encode, key

BIN = Path(os.getenv("DRIFT_BIN", ROOT / "drift")).resolve(strict=True)

# Both selected directory names sort before intervening punctuation siblings.
# A page starting at a sibling can contain the first child.
GROUPS = [
    ["", "README"],
    ["archive", "archive/v1"],
    ["shot"],
    ["shot-extra"],
    ["shot.note", "shot/albedo", "shot/link"],
    ["shot/mesh", "shot/mesh-extra"],
    ["shot/mesh.note", "shot/mesh/body"],
    ["shot/mesh/eye", "shot/mesh/顔"],
    ["shot/render", "shot/étoile", "shot2"],
    ["trailer"],
]


class Selection(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name)
        self.store = self.work / "store"
        self.env = dict(os.environ, DRIFT_STORE=str(self.store))
        for name in ("DRIFT_CACHE", "DRIFT_CACHE_BYTES"):
            self.env.pop(name, None)
        self.entries = {name: self.entry(name) for group in GROUPS for name in group}
        self.pages = [[group[0], self.page(group)] for group in GROUPS]
        self.base = self.commit(self.pages)

    def put(self, kind, data):
        oid = digest(data)
        dest = self.store / key(kind, oid)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(data)
        return oid

    def entry(self, name):
        if name in ("", "archive", "shot", "shot/mesh"):
            return dict(kind="dir", mode=0o755, mtime=1)
        if name == "shot/link":
            return dict(kind="link", mode=0o777, mtime=1, target="mesh/body")
        data = name.encode()
        oid = self.put("packs", data)
        loc = [oid, len(data), oid, 0, len(data), []]
        return dict(kind="file", mode=0o644, mtime=1, size=len(data), chunks=[loc])

    def page(self, names):
        rows = [[name, self.entries[name]] for name in names]
        return self.put("pages", zlib.compress(encode(rows), 1))

    def commit(self, pages):
        data = dict(v=1, parents=[], pages=pages, nonce="0" * 32, message="", time_ns=1)
        return self.put("commits", encode(data))

    def cli(self, *args, status=0):
        result = subprocess.run(
            [BIN, "--stats", *args], env=self.env, input=b"", capture_output=True, timeout=20
        )
        self.assertEqual(result.returncode, status, (args, result.stderr))
        return json.loads(result.stderr.splitlines()[-1]) if not status else result.stderr

    def test_projection_matches_full_checkout_and_reads_only_candidate_pages(self):
        full = self.work / "full"
        self.cli("checkout", self.base, full)
        for i, (paths, pages) in enumerate([
            (["shot", "shot/mesh", "shot", "shot/mesh/body"], [0, 2, 4, 5, 6, 7, 8]),
            (["shot/mesh"], [0, 2, 5, 6, 7]),
            (["shot/mesh/body", "shot2"], [0, 2, 5, 6, 8]),
            (["shot/link"], [0, 2, 4]),
            (["shot/mesh/顔"], [0, 2, 5, 7]),
            (["", "trailer"], range(len(GROUPS))),
        ]):
            with self.subTest(paths=paths):
                dest, cache = self.work / f"out{i}", self.work / f"cache{i}"
                flags = [arg for path in paths for arg in ("--only", path)]
                selected = {Path(path) for path in paths}
                expected = {
                    name for name in self.entries if name and any(
                        Path(name).is_relative_to(path) or path.is_relative_to(name)
                        for path in selected
                    )
                }
                stats = self.cli("checkout", self.base, dest, *flags)
                self.assertEqual({str(p.relative_to(dest)) for p in dest.rglob("*")}, expected)
                files = 0
                for name in expected:
                    src, out = full / name, dest / name
                    self.assertEqual(src.lstat().st_mode, out.lstat().st_mode)
                    if src.is_symlink():
                        self.assertEqual(src.readlink(), out.readlink())
                    elif src.is_file():
                        files += 1
                        self.assertEqual(src.read_bytes(), out.read_bytes())
                self.assertEqual(stats["gets"], 1 + len(pages) + files)
                warm = self.cli("prefetch", self.base, "--cache", cache, "--metadata", *flags)
                self.assertEqual(warm["gets"], 1 + len(pages))
                ids = {self.base} | {self.pages[j][1] for j in pages}
                self.assertEqual({p.name for p in cache.glob("*/*") if p.is_file()}, ids)

    def test_unrelated_page_loss_is_scoped_to_excluded_data(self):
        (self.store / key("pages", self.pages[1][1])).unlink()
        cache, dest = self.work / "cache", self.work / "out"
        flags = ["--only", "shot/mesh/body"]
        warm = self.cli("prefetch", self.base, "--cache", cache, *flags)
        self.assertEqual(warm["gets"], 6)
        restored = self.cli("checkout", self.base, dest, "--cache", cache, *flags)
        self.assertEqual(restored["gets"], 0)
        self.assertEqual((dest / "shot/mesh/body").read_text(), "shot/mesh/body")
        for cmd in ("index", "verify", "serve"):
            self.cli(cmd, self.base, status=1)
        self.cli("checkout", self.base, self.work / "full", status=1)
        self.cli("prefetch", self.base, "--metadata", "--cache", cache, status=1)

    def assert_rejected(self, revision, *flags):
        dest = self.work / "out"
        error = self.cli("checkout", revision, dest, *flags, status=1)
        self.assertFalse(dest.exists())
        cache = self.work / f"cache-{revision}"
        self.cli("prefetch", revision, "--metadata", "--cache", cache, *flags, status=1)
        return error

    def test_every_selector_must_exist_even_when_another_covers_it(self):
        for path in ("", "shot", "shot/mesh/body"):
            error = self.assert_rejected(self.base, "--only", path, "--only", "shot/missing")
            self.assertIn(b"no such path: shot/missing", error)

    def test_selected_page_hash_boundary_parent_and_root_validation(self):
        def reject(index, first, names, message):
            pages = self.pages.copy()
            pages[index] = [first, self.page(names)]
            error = self.assert_rejected(self.commit(pages), "--only", "shot/mesh/body")
            self.assertIn(message, error)

        reject(5, "shot/mesh", ["shot/mesh-extra"], b"page boundary mismatch")
        reject(5, "shot/mesh", [*GROUPS[5], "shot/mesh.note"], b"overlapping metadata pages")
        reject(5, "shot/mesh-extra", ["shot/mesh-extra"], b"missing parent")
        self.entries["shot/mesh"] = self.entries["shot/link"]
        reject(5, "shot/mesh", GROUPS[5], b"missing parent")
        self.entries[""] = self.entries["README"]
        reject(0, "", GROUPS[0], b"root must be a directory")
        (self.store / key("pages", self.pages[6][1])).write_bytes(b"corrupt")
        error = self.assert_rejected(self.base, "--only", "shot/mesh/body")
        self.assertIn(b"corrupt object", error)


if __name__ == "__main__":
    unittest.main()
