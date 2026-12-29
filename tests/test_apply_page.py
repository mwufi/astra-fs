"""DRIFT_BIN=/candidate [DRIFT_BASE_BIN=/prior] python3 -IB tests/test_apply_page.py"""

from bisect import bisect_right
import fcntl
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_gateway_small as small
from bridges.cloud.origin import Error, Upload
from reference.driftfs import layout
from reference.driftfs.repo import Repo
from reference.driftfs.store import Conflict
from scripts.astra_auth import Principal

EDIT = b"export const updated = true;\n".ljust(1024)
RECEIPT = "project save ✓\n\nAstra-Upload: " + "a" * 32


def sample(i):
    path = f"src/pkg-{i // 100:04d}/module-{i:06d}.ts"
    return path, f"export const id = {i};\n".encode().ljust(1024)


@unittest.skipUnless(os.getenv("DRIFT_BIN"), "requires a native candidate")
class ApplyPage(unittest.TestCase):
    def setUp(self):
        prior = os.getenv("DRIFT_BASE_BIN")
        self.prior = Path(prior).resolve(strict=True) if prior else None
        self.lab = small.SmallGateway()
        self.lab.addCleanup = self.addCleanup
        self.lab.setUp()
        self.binary = self.lab.native[1]
        self.repo = self.lab.repo
        self.source = self.lab.root / "data"

    def prepare(self, count):
        pack = layout.Packer({}, self.repo.io.put)
        rows = {"src": dict(kind="dir", mode=0o700, mtime=0)}
        for i in range(count):
            path, data = sample(i)
            parent = path.rsplit("/", 1)[0]
            rows.setdefault(parent, dict(kind="dir", mode=0o700, mtime=0))
            rows[path] = small.file(pack.add(data))
        pack.flush()
        return self.lab.publish(rows)

    def command(self, branch, ops, binary=None, name="changes"):
        manifest = self.lab.root / (name + ".json")
        manifest.write_text(json.dumps({"v": 1, "ops": ops}))
        return [binary or self.binary, "--store", self.repo.io.store.root, "--stats", "apply",
                "--base", self.base.id, "-b", branch, "-m", RECEIPT, "--", manifest]

    def apply(self, branch, ops, *, binary=None, status=0, timeout=10):
        run = subprocess.run(self.command(branch, ops, binary), capture_output=True, timeout=timeout)
        self.assertEqual(run.returncode, status, run.stderr)
        if not status:
            snap = self.repo.snapshot(branch)
            self.assertEqual(snap.id, run.stdout.decode().strip())
            self.assertEqual(snap.commit["parents"], [self.base.id])
            self.assertEqual(snap.commit["message"], RECEIPT)
            return snap, json.loads(run.stderr)

    def test_existing_file_matches_general_apply(self):
        self.base = self.repo.snapshot(self.prepare(10_000))
        self.assertGreater(len(self.base.ids), 2)
        first, data = sample(0)
        for op, index, payload, mode, puts in (
            ("put", 5000, EDIT, None, 4),
            ("replace", 9999, data, 0, 3),  # Reuse a chunk from a different page.
        ):
            with self.subTest(op=op):
                path, _ = sample(index)
                self.source.write_bytes(payload)
                edit = dict(op=op, path=path, source="data")
                if mode is not None:
                    edit["mode"] = mode
                expected_mode = self.base.entry(path)["mode"] if mode is None else mode
                control = op + "-general"
                self.repo.fork(self.base.id, control)
                self.repo.fork(self.base.id, op)
                # An idempotent chmod forces the unchanged multi-operation path
                # when no prior executable was supplied.
                ops = [edit] if self.prior else [edit, dict(op="chmod", path=path, mode=expected_mode)]
                expected, _ = self.apply(control, ops, binary=self.prior)
                actual, stats = self.apply(op, [edit])
                self.assertTrue(expected.entries == actual.entries, "metadata or locators differ")
                self.assertEqual(actual.read(path), payload)
                self.assertEqual(actual.entry(path)["mode"], expected_mode)
                self.assertEqual(actual.entry(path)["mtime"], self.source.stat().st_mtime_ns)
                if op == "replace":
                    self.assertLess(bisect_right(self.base.starts, first), bisect_right(self.base.starts, path))
                    self.assertEqual(actual.entry(path)["chunks"], self.base.entry(first)["chunks"])
                self.apply(op, [edit], status=3)
                self.assertEqual(self.repo.head(op)[0], actual.id)
                page = bisect_right(self.base.starts, path) - 1
                self.assertEqual(actual.starts, self.base.starts)
                changed = [i for i, key in enumerate(actual.ids) if key != self.base.ids[i]]
                self.assertEqual(stats["puts"], puts)
                self.assertEqual(changed, [page])

    def test_cross_page_dedup_rejects_damaged_pack(self):
        self.base = self.repo.snapshot(self.prepare(10_000))
        first, data = sample(0)
        target, _ = sample(9999)
        self.assertLess(bisect_right(self.base.starts, first), bisect_right(self.base.starts, target))
        _, _, pack, offset, *_ = self.base.entry(first)["chunks"][0]
        # Damage only the proposed reuse span in this disposable synthetic store.
        with (self.repo.io.store.root / layout.key("packs", pack)).open("r+b") as stream:
            stream.seek(offset)
            stream.write(b"!")
        self.source.write_bytes(data)
        self.apply("main", [dict(op="put", path=target, source="data")], status=1)
        self.assertEqual(self.repo.head("main")[0], self.base.id)

    def test_split_page_edges_and_insertion(self):
        # Force real v1 midpoint splits in the fixture without a 64 MiB page.
        with patch.object(layout, "MAX_PAGE", 180):
            pin = self.lab.publish({name: small.file() for name in "abcd"})
        self.base = self.repo.snapshot(pin)
        self.assertEqual(self.base.starts, ["", "b", "c"])
        self.source.write_bytes(EDIT)
        created, _ = self.apply("main", [dict(op="put", path="bb", source="data")])
        self.assertEqual(created.starts, [""])
        self.assertEqual(created.read("bb"), EDIT)
        for path in "abcd":
            self.assertEqual(created.entry(path), self.base.entry(path))
        for path in "abcd":  # Last row before a boundary, singleton, first and final rows.
            with self.subTest(path=path):
                self.repo.fork(pin, path)
                result, stats = self.apply(path, [dict(op="put", path=path, source="data")])
                self.assertEqual(result.starts, self.base.starts)
                self.assertEqual(result.read(path), EDIT)
                self.assertEqual(stats["puts"], 4)
                changed = [i for i, oid in enumerate(result.ids) if oid != self.base.ids[i]]
                self.assertEqual(changed, [bisect_right(self.base.starts, path) - 1])

    def test_identical_repeat_still_publishes_a_successor(self):
        self.base = self.repo.snapshot(self.prepare(1))
        self.source.write_bytes(EDIT)
        ops = [dict(op="put", path=sample(0)[0], source="data")]
        self.base, _ = self.apply("main", ops)
        result, stats = self.apply("main", ops)
        self.assertNotEqual(result.id, self.base.id)
        self.assertEqual(result.commit["pages"], self.base.commit["pages"])
        self.assertEqual(stats["puts"], 2)  # Commit and branch only.

    def test_only_one_fully_staged_replacement_can_advance(self):
        self.base = self.repo.snapshot(self.prepare(1))
        path = sample(0)[0]
        root = self.repo.io.store.root
        children = []
        lock = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
        try:
            # Block only the final CAS. Both candidates must pass the initial head check.
            fcntl.flock(lock, fcntl.LOCK_EX)
            for name in ("left", "right"):
                (self.lab.root / name).write_text(name)
                args = self.command("main", [dict(op="put", path=path, source=name)], name=name)
                children.append(subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE))
            deadline = time.monotonic() + 5
            while True:
                candidates = {p.name for p in (root / "commits").glob("*/*") if len(p.name) == 64}
                candidates -= {self.base.id, self.lab.base.id}
                if len(candidates) == 2:
                    break
                self.assertTrue(all(p.poll() is None for p in children), "writer exited before CAS")
                self.assertLess(time.monotonic(), deadline, "missing staged commit")
                time.sleep(0.01)
            self.assertEqual(self.repo.head("main")[0], self.base.id)
            fcntl.flock(lock, fcntl.LOCK_UN)
            replies = [p.communicate(timeout=5) for p in children]
        finally:
            os.close(lock)
            for child in children:
                if child.poll() is None:
                    child.kill()
                child.communicate()
        codes = [p.returncode for p in children]
        self.assertEqual(sorted(codes), [0, 3], replies)
        winner = codes.index(0)
        tip = self.repo.snapshot("main")
        self.assertIn(tip.id, candidates)
        self.assertEqual(tip.id, replies[winner][0].decode().strip())
        self.assertEqual(tip.read(path), (b"left", b"right")[winner])
        self.assertEqual(tip.commit["parents"], [self.base.id])

    def test_gateway_recovers_only_the_correct_upload_id(self):
        pin = self.prepare(1)
        actor = Principal("editor", "a" * 64, "main", "src", False, None)
        fields = dict(branch="main", base=pin, path=sample(0)[0], size=len(EDIT),
                      sha256=hashlib.sha256(EDIT).hexdigest(), message="project save ✓")
        spec = Upload.parse(fields)
        self.source.write_bytes(EDIT)
        with self.lab.serve():
            staging = self.lab.server.staging
            with self.assertRaises(Error) as denied:
                staging.begin(actor, Upload.parse(dict(fields, path="src-other/file")))
            self.assertEqual(denied.exception.status, 403)
            key = staging.begin(actor, spec)["id"]
            canonical = actor.id.encode() + b"\0" + layout.encode(fields)
            self.assertEqual(key, hashlib.sha256(canonical).hexdigest()[:32])
            staging.append(actor, key, 0, EDIT, spec.sha256)
            tip = staging.commit(actor, key)["commit"]
            self.assertEqual(self.repo.snapshot(tip).commit["message"], spec.receipt_message(key))
            self.assertEqual(staging.begin(actor, spec)["commit"], tip)
            origin = self.lab.server.origin
            self.assertEqual(origin.recover(spec, key, self.source), tip)
            other = ("0" if key[0] != "0" else "1") + key[1:]
            with self.assertRaises(Conflict):
                origin.recover(spec, other, self.source)
            self.assertEqual(self.repo.head("main")[0], tip)

    def test_single_put_rejects_linked_source(self):
        self.base = self.repo.snapshot(self.prepare(1))
        self.source.write_bytes(EDIT)
        os.link(self.source, self.lab.root / "alias")
        self.apply("main", [dict(op="put", path=sample(0)[0], source="data")], status=1)
        self.assertEqual(self.repo.head("main")[0], self.base.id)

    def test_empty_replacement_and_metadata_fallback(self):
        self.base = self.repo.snapshot(self.prepare(1000))
        path = sample(999)[0]
        page = bisect_right(self.base.starts, path) - 1
        self.source.write_bytes(b"")
        os.utime(self.source, ns=(1_700_000_000_000_000_123,) * 2)
        result, stats = self.apply("main", [dict(op="put", path=path, source="data", mode=0o751)])
        self.assertEqual(result.entry(path)["size"], 0)
        self.assertEqual(result.entry(path)["chunks"], [])
        self.assertEqual(result.entry(path)["mode"], 0o751)
        self.assertEqual(result.entry(path)["mtime"], self.source.stat().st_mtime_ns)
        self.assertEqual([i for i, key in enumerate(result.ids) if key != self.base.ids[i]], [page])
        self.assertEqual(stats["puts"], 3)
        self.base = result
        self.source.write_bytes(b"new")
        moved, _ = self.apply("main", [
            dict(op="put", path=path, source="data"),
            dict(op="chmod", path=path, mode=0o600),
            dict(op="rename", path=path, to="src/pkg-0009/moved.ts"),
        ])
        self.assertNotIn(path, moved.entries)
        self.assertEqual(moved.entry("src/pkg-0009/moved.ts")["mode"], 0o600)
        self.assertEqual(moved.read("src/pkg-0009/moved.ts"), b"new")
        self.assertEqual(self.repo.head("main")[0], moved.id)

    def test_crash_after_immutable_commit_before_ref_can_retry(self):
        self.base = self.repo.snapshot(self.prepare(1000))
        path = sample(999)[0]
        self.source.write_bytes(b"recovered after restart")
        root = self.repo.io.store.root
        before = {p.name for p in (root / "commits").glob("*/*")}
        lock = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
        child = None
        try:
            fcntl.flock(lock, fcntl.LOCK_EX)
            child = subprocess.Popen(self.command("main", [dict(op="put", path=path, source="data")]),
                                     stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            deadline = time.monotonic() + 15
            while {p.name for p in (root / "commits").glob("*/*")} == before:
                self.assertIsNone(child.poll(), "apply exited before staging its immutable commit")
                self.assertLess(time.monotonic(), deadline, "apply did not stage its commit")
                time.sleep(0.005)
            self.assertEqual(self.repo.head("main")[0], self.base.id)
            child.kill()
            child.communicate(timeout=5)
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)
            os.close(lock)
            if child is not None and child.poll() is None:
                child.kill()
                child.communicate(timeout=5)
        cold = Repo(root, workers=1)
        self.assertEqual(cold.snapshot("main").id, self.base.id)
        self.assertEqual(cold.snapshot("main").read(path), sample(999)[1])
        tip, _ = self.apply("main", [dict(op="put", path=path, source="data")])
        self.assertEqual(tip.read(path), b"recovered after restart")
        self.assertEqual(tip.commit["parents"], [self.base.id])

    @unittest.skipUnless(os.getenv("ASTRA_APPLY_SPARSE_2G"), "opt-in 2 GiB source scan")
    def test_sparse_two_gib_replacement_preserves_ranges_and_metadata(self):
        self.base = self.repo.snapshot(self.prepare(1000))
        path = sample(999)[0]
        size = (2 << 30) + 17
        with self.source.open("wb") as stream:
            stream.truncate(size)
            stream.seek(0)
            stream.write(b"begin")
            stream.seek(size - 3)
            stream.write(b"end")
        self.assertLess(self.source.stat().st_blocks * 512, 16 << 20)
        os.utime(self.source, ns=(1_700_000_000_000_000_321,) * 2)
        result, _ = self.apply("main", [dict(op="put", path=path, source="data", mode=0o640)],
                               timeout=240)
        entry = result.entry(path)
        self.assertEqual(entry["size"], size)
        self.assertEqual(sum(loc[1] for loc in entry["chunks"]), size)
        self.assertEqual(entry["mode"], 0o640)
        self.assertEqual(entry["mtime"], self.source.stat().st_mtime_ns)
        for offset, expected in ((0, b"begin"), (1 << 20, b"\0" * 5),
                                 (1 << 30, b"\0" * 5), (size - 3, b"end")):
            self.assertEqual(result.read(path, offset, len(expected)), expected)
        source_hash, restored_hash = hashlib.sha256(), hashlib.sha256()
        with self.source.open("rb") as source:
            for offset in range(0, size, 16 << 20):
                length = min(16 << 20, size - offset)
                original = source.read(length)
                restored = result.read(path, offset, length)
                self.assertEqual(len(original), length)
                self.assertEqual(len(restored), length)
                source_hash.update(original)
                restored_hash.update(restored)
        self.assertEqual(restored_hash.digest(), source_hash.digest())
        self.assertEqual([i for i, key in enumerate(result.ids) if key != self.base.ids[i]],
                         [bisect_right(self.base.starts, path) - 1])


if __name__ == "__main__":
    unittest.main()
