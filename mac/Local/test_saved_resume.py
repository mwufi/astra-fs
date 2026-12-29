"""Restart the packaged sync worker with the key from a completed first sync."""

import contextlib
import io
import json
import signal
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_offline
from scripts import astra_auth


class SavedResume(unittest.TestCase):
    def setUp(self):
        self.mac = test_offline.Offline()
        self.addCleanup(self.mac.doCleanups)
        self.mac.setUp()
        self.lab = self.mac.lab
        with self.mac.helper() as proc:
            self.key = self.mac.wait(proc)["key"]
        self.folder = self.mac.folder

    def resume(self, phase, **options):
        with self.mac.helper(resumeKey=self.key, commit=self.lab.api.head("shots"), **options) as proc:
            return self.mac.wait(proc, phase)

    def rejected(self, **options):
        with self.mac.helper(resumeKey=self.key, expected_exit=1, **options) as proc:
            self.assertEqual(proc.wait(timeout=10), 1)
            self.assertEqual(proc.stdout.read(), b"")

    def test_pending_edit_stays_with_original_folder_and_credential(self):
        note = self.folder / "note.txt"
        note.write_bytes(b"offline edit")
        original = self.folder.with_name("original")
        self.folder.rename(original)
        self.rejected()
        self.assertFalse(self.folder.exists())
        self.folder.mkdir(mode=0o700)
        self.rejected()
        self.assertEqual(list(self.folder.iterdir()), [])
        self.folder.rmdir()
        original.rename(self.folder)
        self.rejected(personal=True)
        self.rejected(branch="main")
        self.rejected(subtree="work/nested")

        # A replacement credential has the same grant but a different folder key.
        out = self.mac.root / "rotated"
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(astra_auth.main([
                "rotate", "--name", "worker", "--auth-file", str(self.mac.root / "clients.json"),
                "--output-dir", str(out),
            ]), 0)
        replacement = (out / "worker.token").read_text().strip()
        self.rejected(token=replacement)
        self.resume("blocked")  # The original credential was revoked.
        with self.mac.helper(token=replacement) as proc:
            fresh = self.mac.wait(proc)
        self.assertNotEqual(fresh["key"], self.key)
        self.assertEqual((self.mac.folder / "note.txt").read_bytes(), b"base")
        self.assertEqual(note.read_bytes(), b"offline edit")
        self.assertEqual(self.lab.api.head("shots"), self.mac.config["commit"])

    def test_recreated_empty_remote_root_still_requires_review(self):
        (self.lab.a / "empty").mkdir()
        self.lab.invoke(self.lab.a)
        self.resume("ready")
        (self.folder / "pending").write_bytes(b"local")
        self.lab.api.json("apply", {
            "branch": "shots", "base": self.lab.api.head("shots"), "message": "move selection",
            "ops": [{"op": "rename", "path": "work", "to": "archive"}],
        })
        self.resume("moved")
        head = self.lab.api.json("apply", {
            "branch": "shots", "base": self.lab.api.head("shots"), "message": "reuse name",
            "ops": [{"op": "mkdir", "path": "work"}],
        })["commit"]
        result = self.resume("review")
        self.assertEqual((result["deletesHere"], result["deletesThere"]), (2, 0))
        self.assertTrue((self.folder / "empty").is_dir())
        self.assertEqual((self.folder / "note.txt").read_bytes(), b"base")
        self.assertEqual((self.folder / "pending").read_bytes(), b"local")
        self.assertEqual(self.lab.api.head("shots"), head)

    def interrupt(self, method, source, target, **options):
        # Kill only the synthetic child between a namespace change and ledger completion.
        code = """
import os, signal, sys
sys.path.insert(0, sys.argv[1])
import offline
method, source, target = sys.argv[2:]
original = getattr(os, method)
def crash(first, second, **options):
    original(first, second, **options)
    if (first, second) == (source, target):
        os.kill(os.getpid(), signal.SIGKILL)
setattr(os, method, crash)
offline.main()
"""
        config = self.mac.config | {"commit": self.lab.api.head("shots")} | options
        args = [sys.executable, "-IB", "-c", code, self.mac.package, method, source, target]
        with self.mac.process(args, status=-signal.SIGKILL) as proc:
            proc.stdin.write(json.dumps(config).encode() + b"\n")
            proc.stdin.close()
            self.assertEqual(proc.wait(timeout=10), -signal.SIGKILL)
        self.assertEqual(len(list(self.folder.glob(".astra-sync-*"))), 1)

    def test_interrupted_manual_removal_is_restored_before_resume_review(self):
        (self.lab.a / "note.txt").unlink()
        head = self.lab.invoke(self.lab.a)["commit"]
        self.interrupt("rename", "note.txt", "old")
        note = self.folder / "note.txt"
        self.assertFalse(note.exists())
        result = self.resume("review")
        self.assertEqual((result["deletesHere"], result["deletesThere"]), (1, 0))
        self.assertEqual(note.read_bytes(), b"base")
        self.assertEqual(list(self.folder.glob(".astra-sync-*")), [])
        self.assertEqual(self.lab.api.head("shots"), head)

    def test_peer_delete_after_crash_during_conflict_install(self):
        note = self.folder / "note.txt"
        note.write_bytes(b"offline edit")
        (self.lab.a / "note.txt").write_bytes(b"peer edit")
        self.lab.invoke(self.lab.a)
        self.interrupt("link", "new", "note.txt", resumeKey=self.key)
        (self.lab.a / "note.txt").unlink()
        head = self.lab.invoke(self.lab.a)["commit"]
        before = self.lab.meter()
        for _ in range(2):
            result = self.resume("review")
            self.assertEqual((result["deletesHere"], result["deletesThere"]), (1, 0))
            self.assertEqual(self.lab.api.head("shots"), head)
            self.assertEqual(self.lab.meter(), before)
            self.assertEqual(note.read_bytes(), b"peer edit")
            copy, = self.folder.glob("*conflict*")
            self.assertEqual(copy.read_bytes(), b"offline edit")
            self.assertEqual(list(self.folder.glob(".astra-sync-*")), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
