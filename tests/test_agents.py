"""Agent-facing inspection, preview, ancestry, and capture guarantees."""

import concurrent.futures
import json
import os
import random
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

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
        self.assertEqual(
            (info["logical_bytes"], info["unique_chunk_bytes"], info["pack_bytes"]), (14, 7, 7)
        )
        self.assertEqual(info["message"], 'a "message"\nline two')
        new = self.replace("code/main", "changed", base, "proposed")
        main = self.replace("asset", "image", base)
        self.assertEqual(
            json.loads(self.cli("diff", base, new, "--json")), [{"op": "M", "path": "code/main"}]
        )
        before = set(self.store.rglob("*"))
        plan = json.loads(self.cli("merge", "proposed", "--base", main, "--dry-run"))
        self.assertEqual(
            plan,
            {"status": "clean", "base": main, "ancestor": base, "incoming": new, "conflicts": []},
        )
        self.assertEqual(set(self.store.rglob("*")), before)
        self.assertEqual(self.cli("head", "main"), main)
        merged = self.cli("merge", plan["incoming"], "--base", plan["base"])
        self.assertEqual(self.cli("cat", merged, "code/main"), "changed")
        self.assertEqual(self.cli("cat", merged, "asset"), "image")
        log = json.loads(self.cli("log", merged, "--json"))
        self.assertEqual([r["id"] for r in log], [merged, main, base])
        self.assertEqual(log[0]["parents"], [main, new])
        self.assertEqual(json.loads(self.cli("verify", merged, "--history"))["commits"], 4)
        self.assertEqual(
            json.loads(self.cli("merge", new, "--base", merged, "--dry-run"))["status"],
            "already-merged",
        )
        # Corrupt a second-parent descriptor, invisible on the first-parent chain.
        self.env["DRIFT_CACHE"] = str(self.work / "cache")
        self.cli("prefetch", new)
        (self.store / "commits" / new[:2] / new).write_bytes(b"bad")
        self.cli("verify", merged)
        self.cli("verify", merged, "--history", status=1)

    def test_merge_path_guard_covers_deletes_modes_and_prefix_collisions(self):
        base = self.start()
        self.cli("fork", base, "candidate")
        (self.src / "code/main").write_text("allowed")
        (self.src / "codegen").write_text("neighbor")
        (self.src / "asset").chmod(0o700)
        (self.src / "link").unlink()
        other = self.cli("push", self.src, "--base", base, "-b", "candidate")
        args = ("merge", other, "--base", base, "--allow-path", "code")
        before = set(self.store.rglob("*"))
        plan = json.loads(self.cli(*args, "--dry-run", status=3))
        self.assertEqual(plan["status"], "outside-scope")
        self.assertEqual(plan["conflicts"], ["asset", "codegen", "link"])
        self.cli(*args, status=3)
        self.assertEqual(self.cli("head", "main"), base)
        self.assertEqual(before, set(self.store.rglob("*")))
        for bad in ["", "../code", "code/", "code/..", "/"]:
            self.cli("merge", other, "--base", base, "--allow-path", bad, status=1)
        self.cli("push", self.src, "--base", base, "--allow-path", "code", status=1)
        approved = (
            *args,
            "--allow-path",
            "asset",
            "--allow-path",
            "link",
            "--allow-path",
            "codegen",
        )
        self.assertEqual(json.loads(self.cli(*approved, "--dry-run"))["status"], "clean")
        merged = self.cli(*approved)
        self.assertEqual(self.cli("diff", merged, other), "")

    def proposals(self):
        base = self.start()
        for name in ["worker-1", "worker-2", "worker-3"]:
            self.cli("fork", base, name)
        first = self.replace("code/main", "code change", base, "worker-1")
        second = self.replace("asset", "asset change", base, "worker-2")
        third = self.replace("code/main", "incompatible", base, "worker-3")
        return base, first, second, third

    def plan(self, *items):
        file = self.work / "plan"
        file.write_text(
            json.dumps(
                {"v": 1, "proposals": [{"id": commit, "paths": paths} for commit, paths in items]}
            )
        )
        return file

    def test_reviewed_batch_has_one_lineage_and_no_preview_writes(self):
        base, first, second, _ = self.proposals()
        file = self.plan((first, ["code"]), (second, ["asset"]))
        args = ("integrate", file, "--base", base)
        before = set(self.store.rglob("*"))
        preview = json.loads(self.cli(*args, "--dry-run"))
        self.assertEqual(
            preview,
            {
                "status": "clean",
                "base": base,
                "proposals": 2,
                "changes": [{"op": "M", "path": "asset"}, {"op": "M", "path": "code/main"}],
            },
        )
        self.assertEqual(set(self.store.rglob("*")), before)
        self.assertEqual(self.cli("head", "main"), base)
        result = self.cli(*args)
        self.assertEqual(self.cli("head", "main"), result)
        self.assertEqual(self.cli("cat", result, "code/main"), "code change")
        self.assertEqual(self.cli("cat", result, "asset"), "asset change")
        log = json.loads(self.cli("log", result, "--json"))
        self.assertEqual(
            [row["parents"] for row in log], [[log[1]["id"], second], [base, first], []]
        )
        self.assertEqual(json.loads(self.cli("verify", result, "--history"))["commits"], 5)
        self.assertEqual(json.loads(self.cli(*args, "--dry-run", status=3))["status"], "stale")
        self.cli(*args, status=3)
        self.assertEqual(self.cli("head", "main"), result)

    def test_late_batch_rejection_never_publishes_an_earlier_change(self):
        base, first, second, third = self.proposals()
        child = self.replace("asset", "next", second, "worker-2")
        for candidate, scope, reason in [
            (third, "code", "conflict"),
            (second, "code", "outside-scope"),
            (child, "asset", "wrong-base"),
        ]:
            file = self.plan((first, ["code"]), (candidate, [scope]))
            args = ("integrate", file, "--base", base)
            preview = json.loads(self.cli(*args, "--dry-run", status=3))
            self.assertEqual((preview["status"], preview["incoming"]), (reason, candidate))
            self.cli(*args, status=3)
            self.assertEqual(self.cli("head", "main"), base)
            self.assertEqual(self.cli("cat", "main", "code/main"), "initial")
            self.cli("verify", "main", "--history")

    def test_merge_and_batch_check_changed_bytes_at_publication(self):
        base, first, second, _ = self.proposals()
        self.env["DRIFT_CACHE"] = str(self.work / "cache")
        self.cli("prefetch", second)
        batch = ("integrate", self.plan((first, ["code"]), (second, ["asset"])), "--base", base)
        merge = ("merge", second, "--base", base)
        for args in [batch, merge]:
            self.cli(*args, "--dry-run")
        pack = Repo(self.store).snapshot(second).entry("asset")["chunks"][0][2]
        path = self.store / "packs" / pack[:2] / pack
        path.write_bytes(b"!" * path.stat().st_size)
        self.assertEqual(self.cli("cat", second, "asset"), "asset change")
        for args in [batch, merge]:
            self.cli(*args, "--dry-run", status=1)
            self.cli(*args, status=1)
            self.assertEqual(self.cli("head", "main"), base)
            self.cli("verify", "main", "--history")

    def test_batch_requires_distinct_pins_and_nonempty_portable_scopes(self):
        base, first, _, _ = self.proposals()
        valid = (first, ["code"])
        before = set(self.store.rglob("*"))
        for bad in [
            [],
            [valid, valid],
            [("worker-1", ["code"])],
            [(first, [])],
            [(first, [""])],
            [(first, ["../code"])],
            [(first, ["code"] * 129)],
            [valid] * 129,
        ]:
            self.cli("integrate", self.plan(*bad), "--base", base, status=1)
        self.cli("integrate", self.plan(valid), status=1)
        self.cli("integrate", self.plan(valid), "--base", base, "--allow-path", "code", status=1)
        self.assertEqual(set(self.store.rglob("*")), before)
        self.assertEqual(self.cli("head", "main"), base)

    def test_granted_root_cannot_become_a_link_to_a_sibling(self):
        base = self.start()
        self.cli("fork", base, "worker")
        (self.src / "code/main").unlink()
        (self.src / "code").rmdir()
        (self.src / "code").symlink_to("asset")
        change = self.cli("push", self.src, "--base", base, "-b", "worker")
        for args in [
            ("merge", change, "--allow-path", "code"),
            ("integrate", self.plan((change, ["code"]))),
        ]:
            plan = json.loads(self.cli(*args, "--base", base, "--dry-run", status=3))
            self.assertEqual((plan["status"], plan["conflicts"]), ("outside-scope", ["code"]))
            self.cli(*args, "--base", base, status=3)
        self.assertEqual(self.cli("head", "main"), base)

    def test_contending_integrations_publish_only_one_complete_group(self):
        base = self.start()
        plans = []
        for i in range(8):
            pair = []
            for path in ["asset", "code/main"]:
                name = f"worker-{i}-{len(pair)}"
                self.cli("fork", base, name)
                child = self.replace(path, str(i), base, name)
                pair.append((child, [path]))
            file = self.plan(*pair).rename(self.work / f"plan-{i}")
            plans.append((file, pair))

        def attempt(item):
            return subprocess.run(
                [BIN, "integrate", item[0], "--base", base],
                env=self.env,
                capture_output=True,
                text=True,
                timeout=30,
            )

        with concurrent.futures.ThreadPoolExecutor(8) as pool:
            outcomes = list(pool.map(attempt, plans))
        self.assertEqual(sorted(r.returncode for r in outcomes), [0] + [3] * 7)
        winner = next(i for i, r in enumerate(outcomes) if r.returncode == 0)
        tip = self.cli("head", "main")
        self.assertEqual(tip, outcomes[winner].stdout.strip())
        for path in ["asset", "code/main"]:
            self.assertEqual(self.cli("cat", tip, path), str(winner))
        feed = json.loads(self.cli("changes", tip, "--since", base))
        self.assertEqual(
            [c["parents"][1] for c in feed["commits"]], [item[0] for item in plans[winner][1]]
        )
        self.assertEqual(json.loads(self.cli("verify", tip, "--history"))["commits"], 5)

    def test_revert_requires_readable_old_data(self):
        (self.src / "file").write_bytes(b"old")
        base = self.cli("push", self.src)
        self.env["DRIFT_CACHE"] = str(self.work / "cache")
        self.cli("prefetch", base)
        head = self.replace("file", "new", base)
        pack = Repo(self.store).snapshot(base).entry("file")["chunks"][0][2]
        (self.store / "packs" / pack[:2] / pack).unlink()
        self.cli("verify", head)
        self.cli("revert", base, "--base", head, status=1)
        self.assertEqual(self.cli("head", "main"), head)
        self.assertEqual(self.cli("cat", head, "file"), "new")

    def test_reuse_requires_complete_origin_bytes(self):
        base = self.start()
        self.env["DRIFT_CACHE"] = str(self.work / "cache")
        self.cli("prefetch", base)
        self.edit.write_text("initial")
        manifest = self.work / "ops"
        manifest.write_text(
            json.dumps({"v": 1, "ops": [{"op": "create", "path": "added", "source": "edit"}]})
        )
        pack = Repo(self.store).snapshot(base).entry("asset")["chunks"][0][2]
        location = self.store / "packs" / pack[:2] / pack
        for damage in ["corrupt", "missing"]:
            if damage == "corrupt":
                location.write_bytes(b"!" * location.stat().st_size)
            else:
                location.unlink()
            for args in [("replace", "asset", self.edit), ("apply", manifest), ("push", self.src)]:
                self.cli(*args, "--base", base, status=1)
                self.assertEqual(self.cli("head", "main"), base)

    def test_equal_edits_use_the_verified_incoming_pack(self):
        base = self.start()
        self.cli("fork", base, "worker")
        left = self.replace("asset", "incoming", base)
        (self.src / "asset").write_text("incoming")
        (self.src / "extra").write_text("extra")
        right = self.cli("push", self.src, "--base", base, "-b", "worker")
        pack = Repo(self.store).snapshot(left).entry("asset")["chunks"][0][2]
        (self.store / "packs" / pack[:2] / pack).unlink()
        self.cli("verify", right)
        merged = self.cli("merge", right, "--base", left)
        self.assertEqual(self.cli("cat", merged, "asset"), "incoming")
        self.cli("verify", merged)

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
        self.assertEqual(
            json.loads(self.cli("--store", target, "verify", "archive", "--history"))["commits"], 4
        )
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
        self.assertEqual(
            json.loads(self.cli("changes", "main", "--since", merged))["cursor"], latest
        )
        batch = json.loads(self.cli("changes", "main", "--since", base))
        self.assertEqual([r["id"] for r in batch["commits"]], [first, merged, latest])
        self.assertEqual(batch["changes"], [])  # Net tree reverted, history retained.
        empty = json.loads(self.cli("changes", "main", "--since", latest))
        self.assertEqual(empty["commits"], [])
        self.assertEqual(empty["cursor"], latest)
        self.cli("changes", "main", "--since", other, status=3)
        self.cli("changes", "main", "--since", base, "-n", "0", status=1)
        self.cli("changes", "main", status=1)
        self.cli("log", "a" * 64, "-n", "0", "--json", status=1)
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
        ops.write_text(
            json.dumps(
                {
                    "v": 1,
                    "ops": [
                        {"op": "replace", "path": "asset", "source": "edit"},
                    ],
                }
            )
        )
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
        self.capture_race(truncate=True)

    def test_same_length_source_swap_after_inventory_fails_safely(self):
        self.capture_race(truncate=False)

    def capture_race(self, truncate):
        later = self.src / "z"
        later.write_bytes(b"old")
        path = self.src / "large"
        with path.open("wb") as file:
            file.truncate(192 << 20)
        child = subprocess.Popen(
            [BIN, "push", self.src], env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE
        )
        try:
            deadline = time.monotonic() + 20
            while not (self.store / "packs").exists():
                if child.poll() is not None or time.monotonic() >= deadline:
                    self.fail("could not synchronize after first pack")
                time.sleep(0.001)
            if truncate:
                with path.open("r+b") as f:
                    f.truncate(0)
            else:
                self.edit.write_bytes(b"new")
                self.edit.chmod(0o755)
                self.edit.replace(later)
            out, err = child.communicate(timeout=20)
            self.assertEqual(child.returncode, 1, (out, err))
            self.assertFalse((self.store / "refs/main").exists())
        finally:
            if child.poll() is None:
                child.kill()
                child.communicate()


if __name__ == "__main__":
    unittest.main(verbosity=2)
