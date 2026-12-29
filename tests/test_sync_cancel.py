"""Pause an in-flight sync against a disposable gateway, then reopen its ledger."""

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]
import test_astra_sync as peer
from scripts import astra_sync


class Paused(Exception):
    pass


class SyncCancellation(unittest.TestCase):
    def setUp(self):
        self.lab = peer.SyncTest()
        self.addCleanup(self.lab.doCleanups)
        self.lab.setUp()
        self.lab.seed()

    def pause_when(self, condition):
        def checkpoint():
            if condition():
                raise Paused

        with self.lab.session(self.lab.a) as (session, api):
            worker = astra_sync.Sync(session.args, session.folder, checkpoint=checkpoint)
            with self.assertRaises(Paused):
                worker.once(api)

    def test_restart_after_first_publication_skips_completed_upload(self):
        lab = self.lab
        (lab.a / "a").write_bytes(b"one")
        (lab.a / "b").write_bytes(b"two")
        base = lab.api.head("shots")
        before = lab.meter()["upload_bytes"]
        self.pause_when(lambda: lab.api.head("shots") != base)
        self.assertEqual(lab.paths(), {"work", "work/note.txt", "work/a"})
        self.assertEqual(lab.meter()["upload_bytes"] - before, 3)
        self.assertEqual(lab.invoke(lab.a)["uploaded"], 1)
        self.assertEqual(lab.meter()["upload_bytes"] - before, 6)
        self.assertEqual(lab.invoke(lab.b)["downloaded"], 2)
        self.assertEqual((lab.b / "a").read_bytes(), b"one")
        self.assertEqual((lab.b / "b").read_bytes(), b"two")

    def test_stop_after_staging_before_commit(self):
        lab = self.lab
        (lab.a / "note.txt").write_bytes(b"next")
        base = lab.api.head("shots")
        before = lab.meter()["upload_bytes"]
        self.pause_when(lambda: lab.meter()["upload_bytes"] > before)
        self.assertEqual(lab.api.head("shots"), base)
        self.assertEqual(lab.invoke(lab.a)["uploaded"], 1)
        self.assertEqual(lab.meter()["upload_bytes"] - before, 4)

    def test_stop_between_metadata_batches(self):
        lab = self.lab
        for i in range(257):
            (lab.a / f"dir{i}").mkdir()
        base = lab.api.head("shots")
        self.pause_when(lambda: lab.api.head("shots") != base)
        self.assertEqual(len(lab.paths() - {"work", "work/note.txt"}), 256)
        self.assertEqual(lab.invoke(lab.a)["created_remote_dirs"], 1)

    def test_cancel_during_download_keeps_prior_file(self):
        lab = self.lab
        (lab.b / "note.txt").write_bytes(b"new")
        lab.invoke(lab.b)
        before = lab.meter()["file_bytes"]
        self.pause_when(lambda: lab.meter()["file_bytes"] > before)
        note = lab.a / "note.txt"
        self.assertEqual(note.read_bytes(), b"base")
        self.assertEqual(list(lab.a.glob(".astra-sync-*")), [])
        self.assertEqual(lab.invoke(lab.a)["downloaded"], 1)
        self.assertEqual(note.read_bytes(), b"new")

    def test_pending_pause_allows_recovery_of_displaced_file(self):
        lab = self.lab
        (lab.b / "note.txt").write_bytes(b"new")
        lab.invoke(lab.b)
        lab.interrupt_operation("rename", "old")
        note = lab.a / "note.txt"
        self.assertFalse(note.exists())
        self.pause_when(lambda: True)
        self.assertEqual(note.read_bytes(), b"base")
        self.assertEqual(list(lab.a.glob(".astra-sync-*")), [])
        self.assertEqual(lab.invoke(lab.a)["downloaded"], 1)
        self.assertEqual(note.read_bytes(), b"new")

    def test_stop_between_local_deletions(self):
        lab = self.lab
        (lab.b / "other").write_bytes(b"keep")
        lab.invoke(lab.b)
        lab.invoke(lab.a)
        (lab.b / "note.txt").unlink()
        (lab.b / "other").unlink()
        lab.invoke(lab.b)
        self.pause_when(lambda: not (lab.a / "note.txt").exists())
        self.assertEqual((lab.a / "other").read_bytes(), b"keep")
        self.assertEqual(lab.invoke(lab.a)["deleted_local"], 1)
        self.assertEqual(list(lab.a.iterdir()), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
