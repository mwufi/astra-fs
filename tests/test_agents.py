"""Agent-facing inspection, preview, ancestry, and capture guarantees."""

import json
import os
from pathlib import Path
import random
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "reference"))
from driftfs.repo import Repo

BIN = Path(os.getenv("DRIFT_BIN", ROOT / "drift")).resolve(strict=True)


class Agents(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name)
        self.src = self.work / "src"
        self.store = self.work / "store"
        self.src.mkdir()
        self.env = dict(os.environ, DRIFT_STORE=str(self.store))
        self.env.pop("DRIFT_CACHE", None)
        self.edit = self.work / "edit"

    def cli(self, *args, status=0):
        result = subprocess.run([BIN, *args], env=self.env, capture_output=True, timeout=60)
        self.assertEqual(result.returncode, status, (args, result.stderr))
        return result.stdout.decode().strip()

    def start(self):
        (self.src / "code").mkdir()
        (self.src / "code/main").write_text("initial")
        (self.src / "asset").write_text("initial")
        (self.src / "link").symlink_to("asset")
        return self.cli("push", self.src, "-m", 'a "message"\nline two')

    def replace(self, path, data, base, branch="main"):
        self.edit.write_text(data)
        return self.cli("replace", path, self.edit, "--base", base, "-b", branch)

    def test_metadata_and_nonmutating_merge_preview(self):
        self.assertEqual(json.loads(self.cli("branches")), [])
        base = self.start()
        self.cli("fork", base, "proposed")
        self.cli("fork", "main", "agent-1")
        self.assertEqual(json.loads(self.cli("branches")), ["agent-1", "main", "proposed"])
        info = json.loads(self.cli("summary", base))
        self.assertEqual((info["files"], info["directories"], info["links"]), (2, 2, 1))
        self.assertEqual((info["logical_bytes"], info["unique_chunk_bytes"], info["pack_bytes"]),
                         (14, 7, 7))
        self.assertEqual(info["message"], 'a "message"\nline two')
        new = self.replace("code/main", "changed", base, "proposed")
        main = self.replace("asset", "image", base)
        self.assertEqual(json.loads(self.cli("diff", base, new, "--json")),
                         [{"op": "M", "path": "code/main"}])
        before = set(self.store.rglob("*"))
        plan = json.loads(self.cli("merge", "proposed", "--base", main, "--dry-run"))
        self.assertEqual(plan, {"status": "clean", "base": main, "ancestor": base,
                                "incoming": new, "conflicts": []})
        self.assertEqual(set(self.store.rglob("*")), before)
        self.assertEqual(self.cli("head", "main"), main)
        merged = self.cli("merge", plan["incoming"], "--base", plan["base"])
        self.assertEqual(self.cli("cat", merged, "code/main"), "changed")
        self.assertEqual(self.cli("cat", merged, "asset"), "image")
        log = json.loads(self.cli("log", merged, "--json"))
        self.assertEqual([r["id"] for r in log], [merged, main, base])
        self.assertEqual(log[0]["parents"], [main, new])
        self.assertEqual(json.loads(self.cli("verify", merged, "--history"))["commits"], 4)
        self.assertEqual(json.loads(self.cli("merge", new, "--base", merged, "--dry-run"))["status"],
                         "already-merged")
        # Corrupt a second-parent descriptor, invisible on the first-parent chain.
        self.env["DRIFT_CACHE"] = str(self.work / "cache")
        self.cli("prefetch", new)
        (self.store / "commits" / new[:2] / new).write_bytes(b"bad")
        self.cli("verify", merged)
        self.cli("verify", merged, "--history", status=1)

    def test_review_all_conflicts_and_refuse_stale_base(self):
        base = self.start()
        self.cli("fork", base, "other")
        left, right = base, base
        for path in ["code/main", "asset"]:
            left = self.replace(path, "l", left)
            right = self.replace(path, "r", right, "other")
        plan = json.loads(self.cli("merge", right, "--base", left, "--dry-run", status=3))
        self.assertEqual(plan["conflicts"], ["asset", "code/main"])
        self.assertEqual(plan["status"], "conflict")
        self.cli("merge", right, "--base", left, status=3)
        stale = json.loads(self.cli("merge", right, "--base", base, "--dry-run", status=3))
        self.assertEqual(stale["status"], "stale")
        self.assertEqual(self.cli("head", "main"), left)
        self.cli("push", self.src, "-b", "unrelated")
        separate = json.loads(self.cli("merge", "unrelated", "--base", left, "--dry-run", status=3))
        self.assertEqual(separate["status"], "unrelated")

    def test_mirror_preserves_both_parents_and_requires_fast_forward(self):
        base = self.start()
        self.cli("fork", base, "worker")
        worker = self.replace("asset", "new", base, "worker")
        main = self.replace("code/main", "winner", base)
        final = self.cli("merge", worker, "--base", main)
        target = self.work / "backup"
        self.cli("mirror", base, target, "-b", "archive")
        self.cli("mirror", "main", target, "-b", "archive", status=3)
        report = json.loads(self.cli("mirror", "main", target, "-b", "archive", "--base", base))
        self.assertEqual((report["mirrored"], report["commits"]), (final, 4))
        self.assertEqual(self.cli("--store", target, "head", "archive"), final)
        self.assertEqual(self.cli("--store", target, "cat", worker, "asset"), "new")
        self.assertEqual(self.cli("--store", target, "cat", main, "code/main"), "winner")
        self.cli("mirror", worker, target, "-b", "archive", "--base", final, status=3)
        self.cli("mirror", final, self.store / "nested", status=1)
        self.cli("mirror", final, self.store, status=1)
        # No dependency on source after transfer.
        self.store.rename(self.work / "offline")
        self.assertEqual(json.loads(self.cli("--store", target, "verify", "archive",
                                            "--history"))["commits"], 4)
        self.assertEqual(Repo(target).snapshot("archive").commit["parents"], [main, worker])

    def test_mirror_cold_checks_source_and_existing_destination_objects(self):
        base = self.start()
        target = self.work / "backup"
        self.cli("mirror", base, target)
        tip = self.replace("asset", "seven!!", base)
        self.env["DRIFT_CACHE"] = str(self.work / "cached")
        self.cli("prefetch", tip)
        loc = Repo(self.store).snapshot(tip).entry("asset")["chunks"][0]
        key = Path("packs", loc[2][:2], loc[2])
        original = (self.store / key).read_bytes()
        (self.store / key).write_bytes(b"corrupt")
        self.cli("mirror", tip, target, "--base", base, status=1)
        self.assertEqual(self.cli("--store", target, "head", "main"), base)
        (self.store / key).write_bytes(original)
        (target / key).parent.mkdir(parents=True, exist_ok=True)
        (target / key).write_bytes(b"corrupt")
        self.cli("mirror", tip, target, "--base", base, status=1)
        self.assertEqual(self.cli("--store", target, "head", "main"), base)

    def test_audit_checks_all_branches_and_honors_detached_pins(self):
        self.cli("audit", status=1)
        base = self.start()
        self.cli("fork", base, "retained")
        proposed = self.replace("asset", "alternate", base, "retained")
        self.cli("fork", base, "draft")
        detached = self.replace("code/main", "unpublished", base, "draft")
        # Simulate a lost CAS leaving unreachable objects in this disposable store.
        (self.store / "refs/draft").unlink()
        (self.store / "packs/noise").write_bytes(b"untouched")
        before = set(self.store.rglob("*"))
        report = json.loads(self.cli("audit", "--inventory"))
        self.assertEqual([x["id"] for x in report["heads"]], [base, proposed])
        self.assertEqual(report["reachable"]["commits"], 2)
        self.assertEqual(report["unreferenced"]["commits"], 1)
        self.assertEqual(report["unreferenced"]["packs"], 1)
        pinned = json.loads(self.cli("audit", "--inventory", "--pin", detached))
        self.assertEqual(pinned["reachable"]["commits"], 3)
        self.assertEqual(pinned["unreferenced"], {"commits": 0, "pages": 0, "packs": 0})
        self.assertEqual(set(self.store.rglob("*")), before)
        self.assertEqual((self.store / "packs/noise").read_bytes(), b"untouched")
        self.cli("audit", "--pin", "f" * 64, status=1)
        self.cli("verify", "main", "--inventory", status=1)
        self.cli("push", self.src, "--pin", base, status=1)
        # Corrupt only the second branch. Audit must read the origin.
        self.env["DRIFT_CACHE"] = str(self.work / "cache")
        self.cli("prefetch", proposed)
        pack = Repo(self.store).snapshot(proposed).entry("asset")["chunks"][0][2]
        (self.store / "packs" / pack[:2] / pack).write_bytes(b"corrupt")
        self.cli("verify", "main")
        self.cli("audit", status=1)

    def test_cursor_survives_merges_reverts_and_new_publishes(self):
        base = self.start()
        self.cli("fork", base, "worker")
        other = self.replace("asset", "other", base, "worker")
        first = self.replace("code/main", "main", base)
        merged = self.cli("merge", other, "--base", first)
        page = json.loads(self.cli("changes", "main", "--since", base, "-n", "1"))
        self.assertEqual((page["tip"], page["cursor"], page["has_more"]), (merged, first, True))
        self.assertEqual(page["changes"], [{"op": "M", "path": "code/main"}])
        latest = self.cli("revert", base, "--base", merged)
        # Continue against the pinned tip, then poll the live branch again.
        last = json.loads(self.cli("changes", page["tip"], "--since", page["cursor"]))
        self.assertEqual(last["cursor"], merged)
        self.assertFalse(last["has_more"])
        self.assertEqual(last["commits"][0]["parents"], [first, other])
        self.assertEqual(last["changes"], [{"op": "M", "path": "asset"}])
        self.assertEqual(json.loads(self.cli("changes", "main", "--since", merged))["cursor"],
                         latest)
        batch = json.loads(self.cli("changes", "main", "--since", base))
        self.assertEqual([r["id"] for r in batch["commits"]], [first, merged, latest])
        self.assertEqual(batch["changes"], [])  # Net tree reverted, history retained.
        empty = json.loads(self.cli("changes", "main", "--since", latest))
        self.assertEqual(empty["commits"], [])
        self.assertEqual(empty["cursor"], latest)
        self.cli("changes", "main", "--since", other, status=3)
        self.cli("changes", "main", "--since", base, "-n", "0", status=1)
        self.cli("changes", "main", status=1)
        self.cli("log", "main", "--since", base, status=1)

    def test_directory_delete_versus_new_child(self):
        base = self.start()
        self.cli("fork", base, "worker")
        fresh = self.src / "code/new"
        fresh.write_text("content")
        other = self.cli("push", self.src, "--base", base, "-b", "worker")
        fresh.unlink()
        (self.src / "code/main").unlink()
        (self.src / "code").rmdir()
        left = self.cli("push", self.src, "--base", base)
        plan = json.loads(self.cli("merge", other, "--base", left, "--dry-run", status=3))
        self.assertEqual(plan["conflicts"], ["code/new"])
        self.cli("merge", other, "--base", left, status=3)
        self.assertEqual(self.cli("head", "main"), left)

    def test_ambiguous_criss_cross_and_misplaced_flags(self):
        base = self.start()
        self.cli("fork", base, "worker")
        left = self.replace("code/main", "new", base)
        right = self.replace("asset", "change", base, "worker")
        first = self.cli("merge", right, "--base", left)
        second = self.cli("merge", left, "--base", right, "-b", "worker")
        plan = json.loads(self.cli("merge", second, "--base", first, "--dry-run", status=3))
        self.assertEqual(plan["status"], "ambiguous")
        for flag in ["--dry-run", "--json", "--history", "--prefetch-packs"]:
            self.cli("push", self.src, flag, "--base", first, status=1)
        self.assertEqual(self.cli("head", "main"), first)

    def test_cached_metadata_cannot_publish_over_origin_loss(self):
        base = self.start()
        self.env["DRIFT_CACHE"] = str(self.work / "cache")
        self.cli("prefetch", base)
        self.edit.write_text("replacement")
        ops = self.work / "ops.json"
        ops.write_text(json.dumps({"v": 1, "ops": [
            {"op": "replace", "path": "asset", "source": "edit"},
        ]}))
        (self.store / "commits" / base[:2] / base).unlink()
        self.assertEqual(self.cli("cat", base, "asset"), "initial")
        self.cli("replace", "asset", self.edit, "--base", base, status=1)
        self.cli("push", self.src, "--base", base, status=1)
        self.cli("apply", ops, "--base", base, status=1)
        self.assertEqual(self.cli("head", "main"), base)
        self.cli("push", self.src, "-b", "scratch", "--cache", self.src / "cache", status=1)

    def test_capture_windows_preserve_v1_boundaries(self):
        # Force a boundary across a 32 MiB read window, with an incomplete tail.
        src = self.src / "asset"
        data = random.Random(19).randbytes((34 << 20) + 117)
        src.write_bytes(data)
        base = self.cli("push", self.src)
        repo = Repo(self.store)
        self.assertEqual(repo.snapshot(base).read("asset"), data)
        py = repo.push("oracle", self.src)
        self.assertEqual(repo.snapshot(base).entry("asset")["chunks"], py.entry("asset")["chunks"])

    def test_truncated_source_does_not_kill_the_publisher(self):
        path = self.src / "large"
        with path.open("wb") as file:
            file.truncate(192 << 20)
        child = subprocess.Popen([BIN, "push", self.src], env=self.env,
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            deadline = time.monotonic() + 20
            while not (self.store / "packs").exists():
                if child.poll() is not None or time.monotonic() >= deadline:
                    self.fail("could not synchronize after first pack")
                time.sleep(0.001)
            with path.open("r+b") as f:
                f.truncate(0)
            out, err = child.communicate(timeout=20)
            self.assertEqual(child.returncode, 1, (out, err))
            self.assertFalse((self.store / "refs/main").exists())
        finally:
            if child.poll() is None:
                child.kill()
                child.communicate()


if __name__ == "__main__":
    unittest.main(verbosity=2)
