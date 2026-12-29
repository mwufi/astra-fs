"""Run python3 -IB tests/test_worktree_plan.py ./drift with Git and a local native build."""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

BINARY = Path(os.getenv("DRIFT_BIN", "./drift")).resolve()
SCRIPT = Path(__file__).resolve().parents[1] / "examples/agent-worktree/plan.py"
A, B = "apps/team/weather", "libs/local tools"
ROOTS = [".gitignore", "README.md", "apps/config.json", "apps/team/notes.txt"]


class WorktreePlan(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.work, self.repo, self.store = (self.root / p for p in ("source", "repo.git", "store"))
        self.env = dict(PATH=os.defpath, HOME=str(self.root), TMPDIR=str(self.root),
                        GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_ALLOW_PROTOCOL="file")
        for name in [*ROOTS, f"{A}/main.ts", f"{A}/src/a.ts", f"{A}-old/omit", f"{B}/tool", "data/omit"]:
            path = self.work / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("node_modules/\n" if name == ".gitignore" else name)
        self.git("init", "-qb", "test", "--template=")

    def git(self, *cmd):
        return subprocess.check_output(
            ["git", "--git-dir", self.repo, "--work-tree", self.work, "-c", "core.hooksPath=/dev/null",
             "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", *cmd],
            env=self.env, cwd=self.work, timeout=30,
        ).decode().strip()

    def drift(self, *cmd):
        p = subprocess.run([BINARY, "--store", self.store, "--stats", *cmd],
                           env=self.env, capture_output=True, check=True, timeout=30)
        return p.stdout.decode().strip(), json.loads(p.stderr.splitlines()[-1])

    def seed(self):
        self.git("add", "--all")
        self.git("commit", "-qm", "fixture")
        self.commit = self.git("rev-parse", "HEAD")
        self.pin, _ = self.drift("push", self.work)

    def invoke(self, *extra, status=0, limits=(1 << 20, 1 << 20, 1000), git_pin=None, pin=None, binary=None):
        trap = str(self.root / "unwanted")
        env = dict(self.env, GIT_DIR=trap, GIT_WORK_TREE=trap, GIT_INDEX_FILE=trap, DRIFT_STORE=trap,
                   DRIFT_CACHE=trap, DRIFT_CACHE_BYTES="invalid", ASTRA_R2_SOCKET=trap)
        logical, size, gets = map(str, limits)
        p = subprocess.run(
            [sys.executable, "-IB", SCRIPT, "--git-dir", self.repo, "--git-pin", git_pin or self.commit,
             "--bin", binary or BINARY, "--store", self.store, "--pin", pin or self.pin, "--include", A,
             "--require-root", "README.md", "--max-logical-bytes", logical,
             "--max-get-bytes", size, "--max-gets", gets, *extra],
            env=env, cwd=self.work, capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(p.returncode, status, (p.stdout, p.stderr))
        self.assertFalse(os.path.lexists(trap))
        return json.loads(p.stdout) if p.stdout else p.stderr

    def test_multiple_cones_match_git_and_native_cold_checkout(self):
        for i in range(140):
            (self.work / A / f"m{i}.ts").write_text(str(i // 2))  # Repeated spans.
        (self.work / "data/omit").write_bytes(bytes(1 << 18))
        self.seed()
        report = self.invoke("--include", B)
        self.assertEqual(report["status"], "preview")
        self.assertEqual(report["skipped"], {})
        self.assertEqual(report["git_pin"], self.commit)
        self.assertEqual(report["pin"], self.pin)
        self.git("sparse-checkout", "set", "--cone", A, B)
        active = sorted(row[2:] for row in self.git("ls-files", "-t").splitlines() if row.startswith("H "))
        self.assertEqual(report["paths"], active)
        self.assertEqual(len(active), 147)
        self.assertTrue(set(ROOTS) <= set(active))
        self.assertEqual(self.git("status", "--porcelain"), "")
        dest = self.root / "checkout"
        flags = [arg for name in active for arg in ("--only", name)]
        pin, stats = self.drift("checkout", self.pin, dest, *flags)
        self.assertEqual(pin, self.pin)
        self.assertEqual(report["cold_total"], {k: stats[k] for k in ("gets", "get_bytes")})
        self.assertEqual(sorted(str(p.relative_to(dest)) for p in dest.rglob("*") if p.is_file()), active)
        self.assertEqual(report["logical_bytes"], sum((dest / p).stat().st_size for p in active))
        for name in active:
            self.assertEqual((dest / name).read_bytes(), (self.work / name).read_bytes())

    def snapshot(self):
        return {p: (p.lstat().st_mtime_ns, p.read_bytes() if p.is_file() else None)
                for p in self.root.rglob("*")}

    def test_sparse_index_expansion_does_not_refresh_source_trees(self):
        self.seed()
        self.git("sparse-checkout", "set", "--cone", "--sparse-index", B)
        self.assertIn("S apps/", self.git("ls-files", "-t", "--sparse"))
        self.assertFalse((self.work / A).exists())
        before = self.snapshot()
        self.assertIn(f"{A}/main.ts", self.invoke()["paths"])
        self.assertEqual(self.snapshot(), before)

    def test_external_index_preserves_untracked_files_and_source(self):
        self.seed()
        index = self.root / "approved index"
        shutil.copyfile(self.repo / "index", index)
        (self.work / B / "tool").write_text("staged elsewhere")
        self.git("add", "--", B)
        (self.work / A / "main.ts").write_text("local edit")
        (self.work / A / "untracked").write_text("mine")
        (self.work / "node_modules").mkdir()
        (self.work / "node_modules/local").write_text("ignored")
        (self.work / ".git").write_text("unrelated marker")
        self.git("update-index", "--split-index")
        self.assertTrue(list(self.repo.glob("sharedindex.*")))

        before = self.snapshot()
        self.assertIn("index differs", self.invoke(status=1))
        self.assertEqual(self.invoke("--index", index)["status"], "preview")
        self.invoke("--checkout", self.work, status=2)
        self.assertEqual(self.snapshot(), before)

    def test_inclusive_limits_and_no_payload_reads(self):
        self.seed()
        (self.store / "packs").rename(self.root / "detached")
        # A tree-only Git pack must also work without any local file payloads.
        for oid in {entry.split()[1] for entry in self.git("ls-files", "--stage").splitlines()}:
            (self.repo / "objects" / oid[:2] / oid[2:]).unlink()
        report = self.invoke()
        _, scan = self.drift("index", self.pin)
        for key in ("gets", "get_bytes"):
            self.assertEqual(report["planning"][key], scan[key] + report["metadata"][key])
        limits = [report["logical_bytes"], report["cold_total"]["get_bytes"], report["cold_total"]["gets"]]
        self.assertEqual(self.invoke(limits=limits)["status"], "preview")
        for i, key in enumerate(("logical_bytes", "get_bytes", "gets")):
            lower = limits.copy()
            lower[i] -= 1
            result = self.invoke(limits=lower, status=3)
            self.assertEqual(result["status"], "rejected")
            self.assertEqual(result["exceeded"], [key])

    def test_metadata_growth_stops_before_helper_exit(self):
        self.seed()
        producer = self.root / "producer"
        blocked = self.root / "blocked"
        # Probe the temporary file size limit with a sparse resize, without writing 64 MiB.
        producer.write_text(
            f"#!{sys.executable}\n"
            "import errno, os, sys\n"
            f"if '--version' in sys.argv: os.execv({str(BINARY)!r}, [{str(BINARY)!r}, '--version'])\n"
            "try: os.ftruncate(1, (64 << 20) + 2)\n"
            "except OSError as exc:\n"
            f"    if exc.errno == errno.EFBIG: open({str(blocked)!r}, 'x').close()\n"
            "sys.exit(1)\n"
        )
        producer.chmod(0o700)
        self.invoke(binary=producer, status=1)
        self.assertTrue(blocked.exists())

    def test_rejects_additions_and_missing_files_inside_cone(self):
        self.seed()
        for name in ("extra", "apps/team/new", f"{A}/src/extra"):
            p = self.work / name
            p.write_text("extra")
            pin, _ = self.drift("push", self.work, "--base", self.pin)
            self.assertIn("sets disagree", self.invoke(pin=pin, status=1))
            self.pin = pin
            p.unlink()
        (self.work / A / "main.ts").unlink()
        pin, _ = self.drift("push", self.work, "--base", self.pin)
        self.assertIn("sets disagree", self.invoke(pin=pin, status=1))

    def test_rejects_astra_link_for_selected_git_file(self):
        self.seed()
        path = self.work / A / "main.ts"
        path.unlink()
        path.symlink_to("src/a.ts")
        pin, _ = self.drift("push", self.work, "--base", self.pin)
        self.assertIn("Astra link", self.invoke(pin=pin, status=1))

    def seed_unsupported(self):
        (self.work / A / "alias").symlink_to("main.ts")
        self.seed()
        self.git("update-index", "--add", "--cacheinfo", f"160000,{self.commit},{A}/vendor")
        self.git("commit", "-qm", "gitlink")
        self.commit = self.git("rev-parse", "HEAD")

    def test_skips_links_and_gitlinks_explicitly(self):
        self.seed_unsupported()
        result = self.invoke(status=4)
        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["skipped"], {f"{A}/alias": "symlink", f"{A}/vendor": "submodule"})
        self.assertEqual(result["paths"], sorted([*ROOTS, f"{A}/main.ts", f"{A}/src/a.ts"]))

    def test_skipped_git_paths_cannot_hide_different_astra_kinds(self):
        alias, vendor = self.work / A / "alias", self.work / A / "vendor"
        self.seed_unsupported()
        vendor.mkdir()
        (vendor / "nested").write_text("submodule contents")
        self.pin, _ = self.drift("push", self.work, "--base", self.pin)
        self.assertNotIn(f"{A}/vendor/nested", self.invoke(status=4)["paths"])
        shutil.rmtree(vendor)
        vendor.write_text("ordinary file")
        self.pin, _ = self.drift("push", self.work, "--base", self.pin)
        self.assertIn("types disagree", self.invoke(status=1))
        vendor.unlink()
        alias.unlink()
        alias.mkdir()
        (alias / "extra").write_text("untracked subtree")
        self.pin, _ = self.drift("push", self.work, "--base", self.pin)
        self.assertIn("types disagree", self.invoke(status=1))

    def test_pins_inclusions_and_roots_are_literal_and_required(self):
        self.seed()
        self.invoke(pin="main", status=1)
        self.invoke(git_pin="HEAD", status=1)
        self.invoke(git_pin=self.git("rev-parse", "HEAD^{tree}"), status=1)
        for name in (".git", "apps/*", "../store", "no/such", "README.md"):
            self.invoke("--include", name, status=1)
        self.invoke("--require-root", "missing", status=1)
        self.invoke("--max-gets", "2", status=1)
        self.invoke(limits=(-1, 1, 1), status=1)


if __name__ == "__main__":
    if len(sys.argv) > 1 and not sys.argv[1].startswith("-"):
        BINARY = Path(sys.argv.pop(1)).resolve()
    unittest.main(verbosity=2)
