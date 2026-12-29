"""Exercise the native v1 client without relying on the reference link policy."""

import hashlib
import json
import os
import subprocess
import tempfile
import unittest
import zlib
from pathlib import Path

BIN = Path(os.getenv("DRIFT_BIN", Path(__file__).resolve().parents[1] / "drift")).resolve()
LINK = "node_modules/.bin/foo"
TARGET = "../foo/bin.js"


class NativePackageLinks(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name)
        self.store = self.root / "store"
        self.src = self.root / "src"
        (self.src / LINK).parent.mkdir(parents=True)
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("DRIFT_")}

    def cli(self, *args, status=0):
        result = subprocess.run(
            [BIN, "--store", self.store, *args], cwd=self.root, env=self.env,
            capture_output=True, text=True, timeout=30, check=False,
        )
        self.assertEqual(result.returncode, status, (args, result.stdout, result.stderr))
        return result.stdout.strip()

    def apply(self, base, *ops, branch="main", status=0):
        manifest = self.root / "ops.json"
        manifest.write_text(json.dumps({"v": 1, "ops": ops}))
        return self.cli("apply", manifest, "--base", base, "-b", branch, status=status)

    def make_package_links(self):
        modules = self.src / "node_modules"
        foo = modules / ".pnpm/foo@1/node_modules/foo"
        bar = modules / ".pnpm/bar@2/node_modules/bar"
        foo.mkdir(parents=True)
        bar.mkdir(parents=True)
        (foo / "bin.js").write_bytes(b"foo")
        (bar / "index.js").write_bytes(b"bar")
        (foo.parent / "bar").symlink_to("../../bar@2/node_modules/bar")
        (modules / "foo").symlink_to(".pnpm/foo@1/node_modules/foo")
        (self.src / LINK).symlink_to(TARGET)
        return (foo.parent / "bar/index.js").relative_to(self.src)

    def test_pnpm_chain_round_trip_and_sparse_link_only(self):
        dependency = self.make_package_links()
        base = self.cli("push", self.src)
        self.cli("verify", base)
        self.assertEqual(json.loads(self.cli("index", base))[LINK]["target"], TARGET)
        full = self.root / "full"
        self.cli("checkout", base, full)
        self.assertEqual(os.readlink(full / LINK), TARGET)
        self.assertEqual((full / LINK).read_bytes(), b"foo")
        self.assertEqual((full / dependency).read_bytes(), b"bar")
        sparse = self.root / "sparse"
        self.cli("checkout", base, sparse, "--only", LINK)
        self.assertEqual(os.readlink(sparse / LINK), TARGET)
        self.assertFalse((sparse / LINK).exists())
        self.assertFalse((sparse / "node_modules/foo").is_symlink())
        self.assertFalse((sparse / "node_modules/.pnpm").exists())

    def test_apply_and_rename_validate_each_intermediate_location_before_capture(self):
        (self.src / "asset").write_bytes(b"asset")
        base = self.cli("push", self.src)
        tip = self.apply(
            base,
            {"op": "symlink", "path": LINK, "target": "../../asset"},
            {"op": "rename", "path": LINK, "to": "node_modules/.bin/tool"},
            {"op": "rename", "path": "node_modules/.bin", "to": "node_modules/bin"},
        )
        self.cli("verify", tip, "--history")
        self.cli("checkout", tip, "out")
        self.assertEqual((self.root / "out/node_modules/bin/tool").read_bytes(), b"asset")
        (self.root / "input").write_bytes(b"new contents")
        before = set(self.store.rglob("*"))
        for src, dest in [("node_modules/bin/tool", "tool"), ("node_modules/bin", "bin")]:
            move = {"op": "rename", "path": src, "to": dest}
            undo = {"op": "rename", "path": dest, "to": src}
            for tail in [[], [undo]]:
                with self.subTest(src=src, undo=bool(tail)):
                    put = {"op": "put", "path": "new", "source": "input"}
                    self.apply(tip, put, move, *tail, status=1)
        self.assertEqual(set(self.store.rglob("*")), before)
        self.assertEqual(self.cli("head", "main"), tip)

    def test_push_apply_and_pending_overlay_reject_unsafe_links(self):
        base = self.cli("push", self.src)
        entries = json.loads(self.cli("index", base))
        spool = self.root / "spool"
        spool.mkdir(mode=0o700)
        for target in ["/abs", "../../../escape", "../foo/../x", "alias/./../x", "../x\0y"]:
            with self.subTest(target=target):
                if "\0" not in target:
                    (self.src / LINK).symlink_to(target)
                    self.cli("push", self.src, "--base", base, status=1)
                    (self.src / LINK).unlink()
                self.apply(base, {"op": "symlink", "path": LINK, "target": target}, status=1)
                entries[LINK] = dict(kind="link", target=target, mode=0o777, mtime=1)
                pending = dict(base=base, entries=entries, dirty={})
                (spool / "pending.json").write_text(json.dumps(pending))
                self.cli("seal", "main", spool, status=1)
        self.assertEqual(self.cli("head", "main"), base)
        entries[LINK]["target"] = TARGET
        (spool / "pending.json").write_text(json.dumps(dict(base=base, entries=entries, dirty={})))
        sealed = self.cli("seal", "main", spool)
        self.assertEqual(json.loads(self.cli("stat", sealed, LINK))[LINK]["target"], TARGET)

    def test_scoped_review_covers_parent_hops(self):
        base = self.cli("push", self.src)
        self.cli("fork", base, "worker")
        op = {"op": "symlink", "path": LINK, "target": TARGET}
        candidate = self.apply(base, op, branch="worker")
        plan = self.root / "plan.json"
        for scope, status in [("node_modules/.bin", 3), ("node_modules", 0)]:
            plan.write_text(json.dumps({"v": 1, "proposals": [{"id": candidate, "paths": [scope]}]}))
            for args in [("merge", candidate, "--allow-path", scope), ("integrate", plan)]:
                report = json.loads(self.cli(*args, "--base", base, "--dry-run", status=status))
                if status:
                    self.assertEqual((report["status"], report["conflicts"]), ("outside-scope", [LINK]))
                    self.cli(*args, "--base", base, status=status)
                else:
                    self.assertEqual(report["status"], "clean")
        self.assertEqual(self.cli("head", "main"), base)

    def raw_snapshot(self, target, link_parent=False):
        # Split the link and its ancestors across independently hashed v1 pages.
        def put(kind, data):
            oid = hashlib.sha256(data).hexdigest()
            path = self.store / kind / oid[:2] / oid
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
            return oid

        directory = dict(kind="dir", mode=0o755, mtime=1)
        parent = dict(kind="link", target=".", mode=0o777, mtime=1) if link_parent else directory
        pages = []
        for name, attrs in [
            ("", directory), ("node_modules", directory), ("node_modules/.bin", parent),
            (LINK, dict(kind="link", target=target, mode=0o777, mtime=1)),
        ]:
            data = json.dumps([[name, attrs]], sort_keys=True, separators=(",", ":")).encode()
            pages.append([name, put("pages", zlib.compress(data, 1))])
        commit = dict(v=1, time_ns=1, nonce="0" * 32, message="", parents=[], pages=pages)
        return put("commits", json.dumps(commit, sort_keys=True, separators=(",", ":")).encode())

    def test_independent_v1_snapshots_reject_escapes_and_symlink_ancestors(self):
        valid = self.raw_snapshot("./..//foo/bin.js")
        self.cli("verify", valid)
        for dest, selection in [("link", LINK), ("dir", "node_modules/.bin")]:
            self.cli("checkout", valid, dest, "--only", selection)
            self.assertEqual(os.readlink(self.root / dest / LINK), "./..//foo/bin.js")
        for target in ["../../../escape", "../alias/../escape", "//absolute", "../nul\0file"]:
            bad = self.raw_snapshot(target)
            self.cli("stat", bad, LINK, status=1)
            self.assert_unrestorable(bad)
        self.assert_unrestorable(self.raw_snapshot(TARGET, link_parent=True))

    def assert_unrestorable(self, revision):
        self.cli("verify", revision, status=1)
        self.cli("verify", revision, "--history", status=1)
        for flags in [(), ("--only", LINK)]:
            self.cli("checkout", revision, "rejected", *flags, status=1)
            self.assertFalse(os.path.lexists(self.root / "rejected"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
