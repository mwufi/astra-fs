"""Exercise the optional read-set check against a real 0.4 native CLI."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/read_set.py"


class ReadSet(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name)
        self.store = self.work / "store"
        self.record_file = self.work / "reads.json"
        self.env = dict(
            os.environ, DRIFT_STORE=str(self.store), DRIFT_CACHE=str(self.work / "cache")
        )
        src = self.work / "src"
        (src / "include/nested").mkdir(parents=True)
        (src / "include/api.h").write_text("v1")
        (src / "client").write_text("v1 v2")
        (src / "alias").symlink_to("include")
        (src / "--奇\n$(echo injected)").write_bytes(b"\0\xff")
        self.base = self.cli("push", src)

    def cli(self, *args):
        return subprocess.check_output([BIN, *args], env=self.env, text=True, timeout=30).strip()

    def tool(self, *args, status=0):
        p = subprocess.run(
            [sys.executable, SCRIPT, "--bin", BIN, *args],
            env=self.env,
            check=False,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(p.returncode, status, (args, p.stdout, p.stderr))
        if status == 1:
            self.assertFalse(p.stdout)
            self.assertEqual(json.loads(p.stderr)["status"], "error")
            return json.loads(p.stderr)
        self.assertFalse(p.stderr)
        return json.loads(p.stdout)

    def record(self, *flags):
        value = self.tool("record", self.base, *flags)
        self.record_file.write_text(json.dumps(value))
        return value

    def check(self, target, status=0):
        report = self.tool("check", self.base, target, self.record_file, status=status)
        self.assertEqual(report["status"], {0: "clean", 1: "error", 3: "stale"}[status])
        if status != 1:
            self.assertEqual((report["base"], report["target"]), (self.base, target))
        return report

    def apply(self, *ops):
        (self.work / "payload").write_text("v2")
        manifest = self.work / "batch.json"
        manifest.write_text(json.dumps({"v": 1, "ops": ops}))
        return self.cli("apply", manifest, "--base", self.base)

    def test_disjoint_edits_pass_alone_but_make_the_combined_client_stale(self):
        self.record("--read", "include/api.h")
        proposals = []
        for branch, path, content in [("worker", "client", "v1"), ("api", "include/api.h", "v2")]:
            self.cli("fork", self.base, branch)
            edit = self.work / "edit"
            edit.write_text(content)
            tip = self.cli("replace", path, edit, "-b", branch, "--base", self.base)
            version = self.cli("cat", tip, "include/api.h")
            self.assertIn(version, self.cli("cat", tip, "client").split())
            proposals.append({"id": tip, "paths": [path]})
        self.assertEqual(self.check(proposals[0]["id"])["changes"], [])
        plan = self.work / "plan"
        plan.write_text(json.dumps({"v": 1, "proposals": proposals}))
        self.cli("fork", self.base, "review")
        staged = self.cli("integrate", plan, "--base", self.base, "-b", "review")
        version = self.cli("cat", staged, "include/api.h")
        self.assertNotIn(version, self.cli("cat", staged, "client").split())
        (change,) = self.check(staged, 3)["changes"]
        self.assertEqual((change["reason"], change["path"]), ("content", "include/api.h"))
        self.assertEqual(self.cli("head", "main"), self.base)
        self.assertEqual(self.cli("head", "review"), staged)

    def test_new_optional_input_and_shallow_listing(self):
        value = self.record("--read", "include/local.h", "--list", "include", "--list", "")
        self.assertEqual(value["reads"][-1]["state"], {"kind": "missing"})
        tip = self.apply(
            {"op": "create", "path": "include/local.h", "source": "payload"},
            {"op": "create", "path": "include/nested/deeper", "source": "payload"},
            {"op": "replace", "path": "include/api.h", "source": "payload"},
        )
        listing, created = self.check(tip, 3)["changes"]
        self.assertEqual((listing["reason"], listing["added"]), ("listing", ["local.h"]))
        self.assertEqual(listing["removed"], [])
        self.assertEqual((created["reason"], created["path"]), ("created", "include/local.h"))
        self.record("--list", "", "--list", "include/nested")
        (nested,) = self.check(tip, 3)["changes"]
        self.assertEqual(nested["added"], ["deeper"])

    def test_name_lookup_does_not_follow_links_or_mask_a_changed_parent(self):
        for path in ("alias", "alias/api.h", "alias/missing", "include/api.h/child"):
            self.tool("record", self.base, "--read", path, status=1)
        self.record("--read", "include/missing", "--read", "client", "--list", "include")
        tip = self.apply(
            {"op": "rename", "path": "include", "to": "saved"},
            {"op": "symlink", "path": "include", "target": "saved"},
            {"op": "delete", "path": "client"},
        )
        changes = self.check(tip, 3)["changes"]
        self.assertEqual(
            [c["reason"] for c in changes], ["type_changed", "deleted", "parent_changed"]
        )

    def test_file_modes_and_unusual_names_are_literal(self):
        name = "--奇\n$(echo injected)"
        self.record("--read=" + name, "--list", "include")
        tip = self.apply(
            {"op": "chmod", "path": name, "mode": 0},
            {"op": "replace", "path": "include/api.h", "source": "payload"},
        )
        (change,) = self.check(tip, 3)["changes"]
        self.assertEqual((change["reason"], change["path"]), ("mode", name))

    def test_mtime_and_pack_placement_do_not_invalidate_a_read(self):
        self.record("--read", "include/api.h", "--list", "include")
        src = self.work / "src"
        (src / "client").write_text("unrelated update")
        os.utime(src / "include/api.h", ns=(1, 1))
        other = self.cli("push", src, "-b", "repacked")

        def header_pack(pin):
            entry = json.loads(self.cli("stat", pin, "include/api.h"))["include/api.h"]
            return entry["chunks"][0][2]

        pack = header_pack(other)
        self.assertNotEqual(header_pack(self.base), pack)
        self.assertFalse(self.check(other)["changes"])
        # Index checks are independent of payload availability.
        (self.store / "packs" / pack[:2] / pack).unlink()
        self.assertFalse(self.check(other)["changes"])

    def test_large_listing_reports_counts_and_bounded_samples(self):
        self.record("--list", "include")
        tip = self.apply(*({"op": "mkdir", "path": f"include/child{i}"} for i in range(8)))
        (listing,) = self.check(tip, 3)["changes"]
        self.assertEqual((listing["added_count"], listing["removed_count"]), (8, 0))
        self.assertEqual(listing["added"], [f"child{i}" for i in range(5)])

    def test_missing_metadata_is_an_error_even_with_a_warm_cache(self):
        self.record("--read", "absent")
        tip = self.apply({"op": "create", "path": "absent", "source": "payload"})
        self.cli("prefetch", tip, "--metadata")
        descriptor = self.store / "commits" / tip[:2] / tip
        page = json.loads(descriptor.read_bytes())["pages"][0][1]
        (self.store / "pages" / page[:2] / page).unlink()
        self.assertIn(tip, self.check(tip, 1)["reason"])
        self.tool("record", tip, "--read", "absent", status=1)
        self.check("0" * 64, 1)
        self.assertEqual(self.cli("head", "main"), tip)

    def test_invalid_selectors_and_modified_evidence_fail_closed(self):
        for args in [
            (),
            ("--read", "../outside"),
            ("--read", "é" * 128),
            ("--read", "include"),
            ("--list", "unknown"),
            ("--read", "a", "--read", "a"),
            tuple(f"--read=x{i}" for i in range(129)),
        ]:
            self.tool("record", self.base, *args, status=1)
        self.tool("record", "main", "--read", "client", status=1)
        value = self.record("--read", "client")
        self.check(self.base)
        self.check("main", 1)
        self.tool("check", "0" * 64, self.base, self.record_file, status=1)
        value["reads"][0]["state"] = {"kind": "missing"}
        for raw in (json.dumps(value), '{"v":1,"v":1}', "[]", "{", " " * 262145):
            self.record_file.write_text(raw)
            self.check(self.base, 1)
        self.record_file.unlink()
        os.mkfifo(self.record_file)
        self.check(self.base, 1)


if __name__ == "__main__":
    BIN = Path(sys.argv.pop(1)).resolve(strict=True)
    unittest.main(verbosity=2)
