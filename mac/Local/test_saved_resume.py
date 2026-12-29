"""Restart the packaged sync worker with the key from a completed first sync."""

import contextlib
import hashlib
import io
import json
import os
import plistlib
import signal
import sqlite3
import stat
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_offline
from scripts import astra_auth

TAG_KEY = "com.apple.metadata:_kMDItemUserTags"
NEW_TAG = plistlib.dumps(["approved\n4"], fmt=plistlib.FMT_BINARY)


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
if source == "new" and sys.platform == "darwin":
    publish = offline.sync.rename_exclusive
    def exclusive(src, name, dst, dest):
        publish(src, name, dst, dest)
        if (name, dest) == (source, target):
            os.kill(os.getpid(), signal.SIGKILL)
    offline.sync.rename_exclusive = exclusive
offline.main()
"""
        config = self.mac.config | {"commit": self.lab.api.head("shots")} | options
        args = [sys.executable, "-IB", "-c", code, self.mac.package, method, source, target]
        with self.mac.process(args, status=-signal.SIGKILL) as proc:
            proc.stdin.write(json.dumps(config).encode() + b"\n")
            proc.stdin.close()
            self.assertEqual(proc.wait(timeout=10), -signal.SIGKILL)
        self.assertEqual(len(list(self.folder.glob(".astra-sync-*"))), 1)

    def start_movie_move(self):
        original, moved = self.folder / "raw.mov", self.folder / "edit.mov"
        with original.open("wb") as stream:
            stream.write(b"head")
            stream.truncate((32 << 20) + 1)
        self.lab.put_xattr(original, TAG_KEY, plistlib.dumps(["review\n6"], fmt=plistlib.FMT_BINARY))
        self.resume("ready")
        self.digest = self.movie_rows()[original.name]["sha"]
        pin = self.peer_move(original, moved)
        self.before = self.lab.meter()
        return original, moved, pin

    def peer_move(self, old, new):
        return self.lab.api.json("apply", {
            "branch": "shots", "base": self.lab.api.head("shots"), "message": "peer rename",
            "ops": [{"op": "rename", "path": "work/" + old.name, "to": "work/" + new.name}],
        })["commit"]

    def movie_rows(self):
        db, = (self.folder.parent / "state").glob("*.sqlite3")
        with contextlib.closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as conn:
            self.assertEqual(conn.execute("PRAGMA quick_check").fetchall(), [("ok",)])
            rows = {k: json.loads(v) for k, v in conn.execute("SELECT key,value FROM state")}
        self.assertNotIn("local", rows)
        self.assertEqual(list(self.folder.glob(".astra-sync-*")), [])
        return {k[1:]: v for k, v in rows.items() if k.startswith("F") and k.endswith(".mov")}

    def assert_movie(self, movie, pin):
        self.assertEqual(self.lab.api.head("shots"), pin)
        self.assertEqual(self.lab.meter(), self.before)
        self.assertEqual(list(self.folder.glob("*.mov")), [movie])
        digest = hashlib.sha256()
        with movie.open("rb") as stream:
            while block := stream.read(1 << 20):
                digest.update(block)
        self.assertEqual(digest.hexdigest(), self.digest)
        self.assertEqual(self.lab.read_xattr(movie, TAG_KEY), NEW_TAG)
        self.assertEqual(stat.S_IMODE(movie.stat().st_mode), 0o400)
        rows = self.movie_rows()
        self.assertEqual(set(rows), {movie.name})
        self.assertEqual(rows[movie.name]["sha"], self.digest)
        self.assertNotIn("moved_to", rows[movie.name])

    @unittest.skipUnless(sys.platform == "darwin", "macOS open-file guard and Finder tags")
    def test_stopped_busy_move_then_peer_revert_and_stale_source_removal(self):
        original, moved, pin = self.start_movie_move()
        with original.open("rb") as reader:
            with self.mac.helper(resumeKey=self.key, commit=pin) as proc:
                self.mac.wait(proc, "retrying")
                proc.terminate()
                self.assertEqual(proc.wait(timeout=5), 0)
            self.assertEqual(reader.read(4), b"head")
            self.assertTrue(os.path.samestat(os.fstat(reader.fileno()), original.stat()))
        self.assertEqual(self.movie_rows()[original.name]["moved_to"], moved.name)
        self.lab.put_xattr(moved, TAG_KEY, NEW_TAG)
        moved.chmod(0o400)
        restored = self.peer_move(moved, original)
        with self.mac.helper(resumeKey=self.key, commit=pin) as proc:
            self.mac.wait(proc, "changed")
        review = self.resume("review")
        self.assertEqual((review["deletesHere"], review["deletesThere"]), (1, 0))
        self.assertEqual(self.lab.read_xattr(moved, TAG_KEY), NEW_TAG)
        # Removing the stale copy must not authorize deleting the peer's restored name.
        original.unlink()
        self.assertEqual(self.resume("ready")["skipped"], 0)
        self.assert_movie(original, restored)
        original.unlink()
        review = self.resume("review")
        self.assertEqual((review["deletesHere"], review["deletesThere"]), (0, 1))

    @unittest.skipUnless(sys.platform == "darwin", "macOS APFS WAL and open-file guard")
    def test_crash_at_busy_probe_then_second_peer_move(self):
        original, moved, _ = self.start_movie_move()
        with original.open("rb") as reader:
            self.interrupt("link", "old", "probe", resumeKey=self.key)
            wal, = (self.folder.parent / "state").glob("*.sqlite3-wal")
            self.assertGreater(wal.stat().st_size, 32)
            self.assertFalse(original.exists())
            self.lab.put_xattr(moved, TAG_KEY, NEW_TAG)
            moved.chmod(0o400)
            final = self.folder / "final.mov"
            tip = self.peer_move(moved, final)
            review = self.resume("review")
            self.assertEqual((review["deletesHere"], review["deletesThere"]), (1, 0))
            self.assertTrue(os.path.samestat(os.fstat(reader.fileno()), original.stat()))
            self.assertFalse(final.exists())
            rows = self.movie_rows()
            self.assertEqual(rows[original.name]["moved_to"], moved.name)
            self.assertEqual(rows[original.name]["id"], rows[moved.name]["id"])
        with self.mac.helper(commit=tip) as proc:
            self.assertEqual(self.mac.wait(proc)["skipped"], 0)
        self.assert_movie(final, tip)

    @unittest.skipUnless(sys.platform == "darwin", "macOS open-file guard and Finder tags")
    def test_peer_revert_with_both_names_retains_newer_metadata_across_a_crash(self):
        original, moved, pin = self.start_movie_move()
        with original.open("rb"), self.mac.helper(resumeKey=self.key, commit=pin) as proc:
            self.mac.wait(proc, "retrying")
        self.lab.put_xattr(moved, TAG_KEY, NEW_TAG)
        moved.chmod(0o400)
        restored = self.peer_move(moved, original)
        review = self.resume("review")
        self.assertEqual((review["deletesHere"], review["deletesThere"]), (1, 0))
        # The read-only, retagged copy is still present alongside the old name.
        self.assertNotEqual(self.lab.read_xattr(original, TAG_KEY), NEW_TAG)
        self.interrupt("link", "new", original.name)
        self.assertEqual(self.resume("review")["deletesHere"], 1)
        self.assertEqual(self.movie_rows()[moved.name]["moved_to"], original.name)
        with self.mac.helper(commit=restored, notifyChanges=True) as proc:
            self.mac.wait(proc)
            self.assertEqual(proc.wait(timeout=5), 0)
        self.assert_movie(original, restored)

    @unittest.skipUnless(sys.platform == "darwin", "local Finder tags")
    def test_peer_revert_preserves_divergent_metadata_for_manual_review(self):
        original, moved = self.folder / "note.txt", self.folder / "edit"
        self.peer_move(original, moved)
        self.interrupt("link", "new", moved.name, resumeKey=self.key)
        self.lab.put_xattr(original, TAG_KEY, NEW_TAG)
        moved.chmod(0o400)
        restored = self.peer_move(moved, original)
        with self.mac.helper(commit=restored) as proc:
            self.mac.wait(proc, "blocked")
        self.assertEqual(self.lab.api.head("shots"), restored)
        self.assertEqual(original.read_bytes(), moved.read_bytes())
        self.assertEqual(self.lab.read_xattr(original, TAG_KEY), NEW_TAG)
        self.assertEqual(stat.S_IMODE(moved.stat().st_mode), 0o400)
        # Even if A already has the desired metadata, B can change before cleanup.
        moved.chmod(0o600)
        with moved.open("rb"), self.mac.helper(commit=restored) as proc:
            self.mac.wait(proc, "retrying")
        moved.chmod(0o400)
        with self.mac.helper(commit=restored) as proc:
            self.mac.wait(proc, "blocked")
        self.assertEqual(stat.S_IMODE(moved.stat().st_mode), 0o400)
        moved.chmod(0o600)
        with self.mac.helper(commit=restored, notifyChanges=True) as proc:
            self.mac.wait(proc)
            self.assertEqual(proc.wait(timeout=5), 0)
        self.assertEqual(self.lab.read_xattr(original, TAG_KEY), NEW_TAG)
        self.assertFalse(moved.exists())

    def reviewed_revert(self, *, interrupted=False, retag=True):
        original, moved = self.folder / "note.txt", self.folder / "edit.txt"
        pin = self.peer_move(original, moved)
        if interrupted:
            self.interrupt("link", "new", moved.name, resumeKey=self.key)
        else:
            with original.open("rb"), self.mac.helper(resumeKey=self.key, commit=pin) as proc:
                self.assertEqual(self.mac.wait(proc, "retrying")["busyCount"], 1)
        if retag:
            self.lab.put_xattr(moved, TAG_KEY, NEW_TAG)
        tip = self.peer_move(moved, original)
        review = self.resume("review")
        self.assertEqual(review["sampleHere"], [moved.name])
        return original, moved, dict(commit=tip, resumeKey=self.key, approvedDeletes=review["reviewKey"])

    @staticmethod
    def edit_open_file(editor):
        # Preserve the original size and mtime while changing the bytes.
        fd = editor.fileno()
        stamp = os.fstat(fd)
        editor.write(b"late")
        editor.flush()
        os.fsync(fd)
        os.utime(fd, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))

    def assert_both_published(self, original, moved):
        self.lab.invoke(self.lab.b)
        for root in (self.folder, self.lab.b):
            self.assertEqual((root / original.name).read_bytes(), b"base")
            self.assertEqual((root / moved.name).read_bytes(), b"late")
        self.assertEqual(self.lab.read_xattr(moved, TAG_KEY), NEW_TAG)
        self.assertEqual(list(self.folder.glob(".astra-sync-*")), [])

    @unittest.skipUnless(sys.platform == "darwin", "guarded Finder move")
    def test_open_original_during_revert_keeps_late_successor_write(self):
        original, moved, approved = self.reviewed_revert()
        with original.open("rb") as reader, moved.open("r+b") as editor, self.mac.helper(
            **approved, notifyChanges=True
        ) as proc:
            self.mac.wait(proc, "retrying")
            self.assertTrue(os.path.samestat(moved.stat(), os.fstat(editor.fileno())))
            self.edit_open_file(editor)
            editor.close()
            self.mac.wait(proc)
            self.assertEqual(proc.wait(timeout=5), 0)
            self.assertTrue(os.path.samestat(original.stat(), os.fstat(reader.fileno())))
        self.assert_both_published(original, moved)

    @unittest.skipUnless(sys.platform == "darwin", "guarded Finder move")
    def test_successor_write_after_reverse_link_survives_restart(self):
        original, moved, approved = self.reviewed_revert(interrupted=True)
        with moved.open("r+b") as editor:
            self.interrupt("link", "new", original.name, **approved)
            self.edit_open_file(editor)
        with self.mac.helper(**approved, notifyChanges=True) as proc:
            self.mac.wait(proc)
            self.assertEqual(proc.wait(timeout=5), 0)
        self.assert_both_published(original, moved)

    @unittest.skipUnless(sys.platform == "darwin", "guarded Finder move")
    def test_busy_revert_keeps_metadata_added_after_removal_approval(self):
        original, moved, approved = self.reviewed_revert(interrupted=True, retag=False)
        original.write_bytes(b"edit")
        with moved.open("rb") as reader, self.mac.helper(**approved, notifyChanges=True) as proc:
            self.assertEqual(self.mac.wait(proc, "retrying")["busyCount"], 1)
            self.assertTrue(os.path.samestat(moved.stat(), os.fstat(reader.fileno())))
            # A was published while removal of B was busy. The user edits B
            # after approval, so those changes were never part of the review.
            self.lab.put_xattr(moved, TAG_KEY, NEW_TAG)
            moved.chmod(0o400)
            reader.close()
            review = self.mac.wait(proc, "review")
        self.assertNotEqual(review["reviewKey"], approved["approvedDeletes"])
        self.assertEqual(review["sampleHere"], [moved.name])
        self.assertEqual(original.read_bytes(), b"edit")
        self.assertEqual(moved.read_bytes(), b"base")
        self.assertEqual(self.lab.read_xattr(moved, TAG_KEY), NEW_TAG)
        self.assertEqual(stat.S_IMODE(moved.stat().st_mode), 0o400)

    @unittest.skipUnless(sys.platform == "darwin", "guarded Finder move")
    def test_live_revert_keeps_late_metadata_after_publishing_original_edit(self):
        original, moved = self.folder / "note.txt", self.folder / "edit.txt"
        pin = self.peer_move(original, moved)
        with original.open("r+b") as editor, self.mac.helper(
            commit=pin, resumeKey=self.key, notifyChanges=True
        ) as proc:
            self.assertEqual(self.mac.wait(proc, "retrying")["busyCount"], 1)
            # Stay in the live session. No manual removal approval is pending.
            with moved.open("rb"):
                self.peer_move(moved, original)
                self.edit_open_file(editor)
                editor.close()
                self.assertEqual(self.mac.wait(proc, "retrying")["busyCount"], 1)
                self.lab.put_xattr(moved, TAG_KEY, NEW_TAG)
                moved.chmod(0o400)
            self.mac.wait(proc, "blocked")
        self.assertEqual(original.read_bytes(), b"late")
        self.assertEqual(moved.read_bytes(), b"base")
        self.assertEqual(self.lab.read_xattr(moved, TAG_KEY), NEW_TAG)
        self.assertEqual(stat.S_IMODE(moved.stat().st_mode), 0o400)
        self.assertFalse(list(self.folder.glob(".astra-sync-*")))

    @unittest.skipUnless(sys.platform == "darwin", "guarded Finder move")
    def test_busy_revert_allows_independent_upload_before_original_closes(self):
        original, moved, approved = self.reviewed_revert()
        (self.folder / "independent").write_bytes(b"other")
        # B is closed. Only the dependency on the open A protects it here.
        with original.open("rb") as reader, self.mac.helper(**approved) as proc:
            state = self.mac.wait(proc, "retrying")
            self.assertEqual((state["busyCount"], state["skipped"]), (1, 0))
            self.assertEqual(reader.read(), b"base")
            self.assertIsNone(self.lab.read_xattr(original, TAG_KEY))
            self.assertEqual(self.lab.read_xattr(moved, TAG_KEY), NEW_TAG)
            self.assertIn("work/independent", self.lab.paths())
            reader.close()
            # The upload advanced the head. Recheck approval for B on that commit.
            review = self.mac.wait(proc, "review")
        self.assertEqual(review["sampleHere"], [moved.name])
        self.assertNotEqual(review["reviewKey"], approved["approvedDeletes"])
        self.resume("ready", approvedDeletes=review["reviewKey"])
        self.assertEqual(self.lab.read_xattr(original, TAG_KEY), NEW_TAG)
        self.assertEqual(original.read_bytes(), b"base")
        self.assertFalse(moved.exists())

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
