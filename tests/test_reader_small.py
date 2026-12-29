"""Exercise serve --batch-small against local v1 objects with the real Blood binary."""

import hashlib
import json
import os
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from reference.driftfs.layout import key
from reference.driftfs.repo import Repo

BINARY = Path(os.getenv("DRIFT_BIN", ROOT / "drift")).resolve()
BATCH = (1 << 64) - 1
MAX = 1 << 20
HEADER = struct.Struct("<QQQ")
HELLO = struct.Struct("<8s64sQ")


def digest(data):
    return hashlib.sha256(data).hexdigest()


def reply(data):
    return struct.pack("<Q", len(data)) + data


def file(*locators):
    return dict(kind="file", mode=0o600, mtime=0, size=sum(loc[1] for loc in locators), chunks=list(locators))


class SmallReader(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.store = self.root / "objects"
        self.repo = Repo(self.store, workers=1)
        source = self.root / "empty"
        source.mkdir()
        self.initial = self.repo.push("main", source)
        self.command = [BINARY, "--store", self.store, "--stats"]
        self.env = dict(PATH=os.defpath, HOME=str(self.root), TMPDIR=str(self.root))

    def packed(self, data):
        pack = digest(data)
        self.repo.io.put(key("packs", pack), data)

        def locate(start, size):
            return [digest(data[start:start+size]), size, pack, start, len(data), []]

        return locate

    def publish(self, **entries):
        self.snapshot = self.repo.publish("main", self.initial.id, dict(self.initial.entries, **entries), {})
        self.rows = {name: i for i, name in enumerate(sorted(self.snapshot.entries))}
        self.base = self.raw(b"")[1]

    def batch(self, *names):
        size = sum(self.snapshot.entries[name]["size"] for name in names)
        return HEADER.pack(BATCH, len(names), size) + b"".join(struct.pack("<Q", self.rows[n]) for n in names)

    def raw(self, requests, flags=("--batch-small",), fail=False):
        proc = subprocess.run([*self.command, "serve", *flags, "--", self.snapshot.id],
                              input=requests, env=self.env, capture_output=True, timeout=20)
        self.assertEqual(proc.returncode, int(fail), proc.stderr)
        magic, pin, size = HELLO.unpack_from(proc.stdout)
        self.assertEqual((magic, pin.decode()), (b"DRIFT/1\n", self.snapshot.id))
        payload = proc.stdout[HELLO.size + size:]
        if fail:
            self.assertEqual(payload, b"")
            self.assertIn(b"drift:", proc.stderr)
            return
        return payload, json.loads(proc.stderr.splitlines()[-1])

    def check(self, requests, expected, gets, fetched, **kwargs):
        payload, stats = self.raw(requests, **kwargs)
        self.assertEqual(payload, expected)
        self.assertEqual(stats["gets"] - self.base["gets"], gets)
        self.assertEqual(stats["get_bytes"] - self.base["get_bytes"], fetched)
        self.assertEqual(stats["puts"], 0)

    def test_unsorted_aliases_and_overlaps_coalesce_without_crossing_unrequested_gaps(self):
        first = self.packed(b"abcDEFgapxyz")
        second = self.packed(b"_42_")
        self.publish(a=file(first(0, 3)), alias=file(first(0, 3)), b=file(first(3, 3)),
                     overlap=file(first(1, 4)), c=file(first(9, 3)), d=file(second(1, 2)))
        # A bad byte in a gap must not force a wider read or fail a selected file.
        (self.store / key("packs", first(0, 3)[2])).write_bytes(b"abcDEFbadxyz")
        batch = self.batch("b", "d", "alias", "c", "a", "overlap")
        for flags in [("--batch-small",), ("--batch-small", "--prefetch-packs")]:
            self.check(batch, reply(b"DEF42abcxyzabcbcDE"), 3, 11, flags=flags)

    def test_full_verified_pack_survives_across_ordinary_and_batch_requests(self):
        pack = self.packed(b"x" * 16384 + b"end")
        self.publish(x=file(pack(0, 16384)), tail=file(pack(16384, 3)))
        batch = self.batch("tail", "x")
        simple = HEADER.pack(self.rows["x"], 13, 4)
        whole = reply(b"end" + b"x" * 16384)
        self.check(batch + simple + batch, whole + reply(b"xxxx") + whole, 1, 16387)
        self.check(simple, reply(b"xxxx"), 1, 16384, flags=())
        self.raw(batch, flags=(), fail=True)

    def test_bad_late_chunk_fails_entire_batch_and_reader_recovers(self):
        loc = self.packed(b"first/last")
        bad = loc(6, 4)
        bad[0] = digest(b"oops")
        self.publish(a=file(loc(0, 5)), b=file(bad))
        self.check(self.batch("a", "b") + HEADER.pack(self.rows["a"], 1, 2),
                   reply(b"") + reply(b"ir"), 3, 14)

    def test_count_byte_and_origin_read_budgets(self):
        data = b"".join(i.to_bytes(2, "little") * 256 for i in range(2048))
        loc = self.packed(data)
        names = [f"f{i:04d}" for i in range(2048)]
        self.publish(**{name: file(loc(i * 512, 512)) for i, name in enumerate(names)})
        self.check(self.batch(*names), reply(data), 1, MAX)
        sparse = names[:128:2]
        expected = b"".join(data[i*1024:i*1024 + 512] for i in range(64))
        self.check(self.batch(*sparse), reply(expected), 64, len(expected))
        # Refuse 65 disjoint spans before any storage reads, then allow a normal read.
        self.check(self.batch(*sparse, names[128]) + HEADER.pack(self.rows[names[0]], 0, 1),
                   reply(b"") + reply(b"\0"), 1, 512)

    def test_invalid_batch_shape_or_selection_terminates_session(self):
        loc = self.packed(b"x" * 16385)
        self.publish(a=file(loc(0, 1)), large=file(loc(0, 16385)), split=file(loc(0, 2), loc(2, 1)),
                     empty=file(), alias=dict(kind="link", mode=0o777, mtime=0, target="a"))
        row = struct.pack("<Q", self.rows["a"])
        for request in [
            HEADER.pack(BATCH, 0, 1), HEADER.pack(BATCH, 2049, 1), HEADER.pack(BATCH, BATCH, 1),
            HEADER.pack(BATCH, 1, 0), HEADER.pack(BATCH, 1, MAX + 1), HEADER.pack(BATCH, 1, BATCH),
            HEADER.pack(BATCH, 1, 2) + row, HEADER.pack(BATCH, 1, 1) + row[:7],
            *[HEADER.pack(BATCH, 1, 1) + struct.pack("<Q", i) for i in
              (0, self.rows["empty"], self.rows["alias"], len(self.rows), BATCH)],
            self.batch("a", "a"), self.batch("large"), self.batch("split"),
        ]:
            with self.subTest(request=request):
                self.raw(request, fail=True)
        p = subprocess.run([*self.command, "head", "--batch-small", "main"],
                           capture_output=True, timeout=10, env=self.env)
        self.assertEqual((p.returncode, p.stdout), (1, b""))


if __name__ == "__main__":
    unittest.main()
