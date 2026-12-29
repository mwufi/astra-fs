"""Desktop folder plans against Blood imports. All storage stays in a temporary directory."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from reference.driftfs.repo import Repo
from reference.driftfs.store import LocalStore
from scripts import astra_folder
from store import s3_bridge

BIN = Path(os.getenv("DRIFT_BIN", ROOT / "drift")).resolve()
DEST = "Projects/🧰/pkg"


class ChangingStore(LocalStore):
    """A deterministic writer between a successful immutable PUT and its reply."""

    def put(self, key, value):
        super().put(key, value)
        stage = os.environ["CHANGE_AT"]
        if key.startswith(stage + "/"):
            source = self.root.parent / "source"
            if stage == "commits":
                # Change bytes already read, retaining file length and mtime.
                early = source / "a"
                st = early.stat()
                early.write_bytes(b"AFTER!")
                os.utime(early, ns=(st.st_atime_ns, st.st_mtime_ns))
            else:
                (source / "z").write_bytes(b"secret")

    def cas(self, key, tag, data):
        (self.root.parent / "attempted-cas").touch()
        super().cas(key, tag, data)


class GuardedImport(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.store = self.root / "store"
        self.repo = Repo(self.store)
        seed = self.root / "seed"
        seed.mkdir()
        (seed / "old").write_bytes(b"retained")
        self.repo.push("main", seed)
        self.source = self.root / "source"
        self.source.mkdir()
        self.env = {
            "PATH": os.environ["PATH"],
            "HOME": str(self.root),
            "DRIFT_STORE": str(self.store),
        }

    def plan(self):
        request = dict(action="plan", branch="main", path=DEST, source=str(self.source))
        plan = astra_folder.run(self.repo, request)
        self.base = plan["base"]
        self.manifest = plan["manifest"]
        self.args = ["import", self.source, DEST, "--base", self.base, "--manifest", self.manifest]

    def cli(self, *args, status=0):
        proc = subprocess.run(
            [BIN, *args], cwd=self.root, env=self.env, capture_output=True, timeout=30
        )
        self.assertEqual(proc.returncode, status, proc.stderr)
        if status:
            self.assertEqual(proc.stdout, b"")
        return proc

    def use_writer(self, stage):
        # Real bridge framing, no SDK, credentials, network or timing assumptions.
        worker = self.root / "worker.py"
        worker.write_text(
            "import sys\n"
            f"sys.path.insert(0, {str(ROOT / 'tests')!r})\n"
            "from test_guarded_import import ChangingStore, s3_bridge\n"
            f"store = ChangingStore({str(self.store)!r})\n"
            "s3_bridge.serve_existing(store, sys.stdin.buffer, sys.stdout.buffer)\n"
        )
        self.env.update(
            DRIFT_STORE="s3://test/guarded", DRIFT_S3_BRIDGE=str(worker), CHANGE_AT=stage
        )

    def test_package_round_trip_with_desktop_review_and_verification(self):
        (self.source / "empty").mkdir()
        (self.source / 'quote"\n\x7f🪁é').touch()
        (self.source / ".bin").mkdir()
        (self.source / "@scope/tool").mkdir(parents=True)
        exe = self.source / "@scope/tool/bin.js"
        exe.write_bytes(b"#!/usr/bin/env node\n")
        exe.chmod(0o751)
        (self.source / ".bin/run").symlink_to("../@scope/tool/bin.js")
        self.plan()
        os.utime(exe, (123456789, 123456789))  # the plan excludes incidental timestamps
        tip = self.cli(*self.args).stdout.decode().strip()
        self.assertEqual(self.repo.snapshot("main").id, tip)
        request = dict(action="verify", path=DEST, source=str(self.source), revision=tip)
        self.assertEqual(astra_folder.run(self.repo, request)["manifest"], self.manifest)
        self.assertEqual(self.cli("cat", tip, "old").stdout, b"retained")
        self.cli(*self.args, status=3)

    def test_malformed_or_stale_plan_never_writes(self):
        exe = self.source / "run"
        exe.write_bytes(b"first")
        exe.chmod(0o755)
        link = self.source / "link"
        link.symlink_to("run")
        self.plan()
        before = set(self.store.rglob("*"))
        for manifest in ["", "bad", "0" * 64, "A" * 64]:
            self.cli(*self.args[:-1], manifest, status=1)
        self.cli(*self.args, "--manifest", self.manifest, status=1)
        self.cli("head", "main", "--manifest", self.manifest, status=1)
        self.cli("import", self.source, "other", *self.args[3:], status=1)
        self.cli("import", "source", *self.args[2:], status=1)
        self.cli("import", str(self.source) + "/.", *self.args[2:], status=1)
        exe.chmod(0o1755)  # same low nine mode bits
        self.cli(*self.args, status=1)
        exe.chmod(0o755)
        link.unlink()
        link.symlink_to("other")
        self.cli(*self.args, status=1)
        link.unlink()
        link.symlink_to("run")
        exe.write_bytes(b"other")
        self.cli(*self.args, status=1)
        self.assertEqual(set(self.store.rglob("*")), before)
        self.assertEqual(self.repo.snapshot("main").id, self.base)

    def test_change_after_commit_staging_aborts_before_cas(self):
        early = self.source / "a"
        early.write_bytes(b"before")
        self.plan()
        self.use_writer("commits")
        failure = self.cli(*self.args, status=1)
        self.assertIn(b"source changed", failure.stderr)
        self.assertEqual(early.read_bytes(), b"AFTER!")
        self.assertFalse((self.root / "attempted-cas").exists())
        self.assertEqual(self.repo.snapshot("main").id, self.base)

    def test_unreviewed_later_file_never_reaches_storage(self):
        first = b"x" * (4 << 20)  # flush one pack before opening z
        (self.source / "a").write_bytes(first)
        (self.source / "z").write_bytes(b"public")
        self.plan()
        self.use_writer("packs")
        packs = self.store / "packs"
        before = set(packs.glob("*/*"))
        failure = self.cli(*self.args, status=1)
        self.assertIn(b"source changed", failure.stderr)
        self.assertEqual((self.source / "z").read_bytes(), b"secret")
        added = set(packs.glob("*/*")) - before
        self.assertEqual(len(added), 1)
        self.assertEqual(added.pop().read_bytes(), first)
        self.assertFalse((self.root / "attempted-cas").exists())
        self.assertEqual(self.repo.snapshot("main").id, self.base)


if __name__ == "__main__":
    unittest.main()
