"""Pause an in-flight sync against a disposable gateway, then reopen its ledger."""

import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]
import test_astra_sync as peer
from scripts import astra_sync
from reference.driftfs.store import LocalStore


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

    def test_offline_pause_restores_displaced_name_from_trusted_journal(self):
        lab = self.lab
        (lab.b / "note.txt").write_bytes(b"new")
        lab.invoke(lab.b)
        lab.interrupt_operation("rename", "old")
        note = lab.a / "note.txt"
        self.assertFalse(note.exists())
        with lab.session(lab.a) as (session, _):
            def stop():
                raise Paused

            worker = astra_sync.Sync(session.args, session.folder, checkpoint=stop)
            with self.assertRaises(Paused):
                worker.once(None)
        self.assertEqual(note.read_bytes(), b"base")
        self.assertEqual(list(lab.a.glob(".astra-sync-*")), [])

    def test_offline_pause_cleans_stage_before_displacement(self):
        lab = self.lab
        (lab.b / "note.txt").write_bytes(b"new")
        lab.invoke(lab.b)
        code = """
import os, sys
sys.path.insert(0, sys.argv.pop(1))
from scripts import astra_sync
rename = os.rename
def stop(src, dst, *args, **kwargs):
    if dst == "old":
        os._exit(67)
    return rename(src, dst, *args, **kwargs)
os.rename = stop
sys.exit(astra_sync.main())
"""
        lab.invoke(lab.a, status=67, target=["-c", code, ROOT])
        note = lab.a / "note.txt"
        self.assertEqual(note.read_bytes(), b"base")
        self.assertEqual(len(list(lab.a.glob(".astra-sync-*"))), 1)
        with lab.session(lab.a) as (session, _):
            def stop():
                raise Paused

            with self.assertRaises(Paused):
                astra_sync.Sync(session.args, session.folder, checkpoint=stop).once(None)
        self.assertEqual(note.read_bytes(), b"base")
        self.assertEqual(list(lab.a.glob(".astra-sync-*")), [])

    def test_offline_recovery_finishes_published_file_then_fences_rewind(self):
        lab = self.lab
        old = lab.api.head("shots")
        (lab.b / "note.txt").write_bytes(b"new")
        lab.invoke(lab.b)
        lab.interrupt_operation("link", "new")
        note = lab.a / "note.txt"
        self.assertEqual(note.read_bytes(), b"new")
        with lab.session(lab.a) as (session, _):
            def stop():
                raise Paused

            with self.assertRaises(Paused):
                astra_sync.Sync(session.args, session.folder, checkpoint=stop).once(None)
            self.assertIsNone(session.ledger.get("local"))
        self.assertEqual(note.read_bytes(), b"new")
        self.assertEqual(list(lab.a.glob(".astra-sync-*")), [])
        store = LocalStore(lab.root / "objects")
        _, tag = store.read_ref("refs/shots")
        store.cas("refs/shots", tag, old.encode("ascii"))
        self.assertIn(b"branch history", lab.invoke(lab.a, status=1))
        self.assertEqual(note.read_bytes(), b"new")

    def test_remote_rewind_precedes_offline_recovery_and_online_fence(self):
        lab = self.lab
        old = lab.api.head("shots")
        (lab.b / "note.txt").write_bytes(b"new")
        lab.invoke(lab.b)
        lab.interrupt_operation("rename", "old")
        note = lab.a / "note.txt"
        self.assertFalse(note.exists())
        store = LocalStore(lab.root / "objects")
        _, tag = store.read_ref("refs/shots")
        store.cas("refs/shots", tag, old.encode("ascii"))
        with lab.session(lab.a) as (session, _):
            def stop():
                raise Paused

            with self.assertRaises(Paused):
                astra_sync.Sync(session.args, session.folder, checkpoint=stop).once(None)
            self.assertIsNone(session.ledger.get("local"))
        self.assertEqual(note.read_bytes(), b"base")
        self.assertEqual(list(lab.a.glob(".astra-sync-*")), [])
        self.assertIn(b"branch history", lab.invoke(lab.a, status=1))
        self.assertEqual(note.read_bytes(), b"base")
        self.assertEqual(lab.api.head("shots"), old)

    def test_offline_recovery_finishes_committed_local_ledger(self):
        lab = self.lab
        (lab.b / "note.txt").write_bytes(b"new")
        lab.invoke(lab.b)
        code = """
import os, sys
sys.path.insert(0, sys.argv.pop(1))
from scripts import astra_sync
commit = astra_sync.Folder.commit_install
def stop(self, job, row):
    commit(self, job, row)
    os._exit(67)
astra_sync.Folder.commit_install = stop
sys.exit(astra_sync.main())
"""
        lab.invoke(lab.a, status=67, target=["-c", code, ROOT])
        self.assertEqual((lab.a / "note.txt").read_bytes(), b"new")
        with lab.session(lab.a) as (session, _):
            self.assertTrue(session.ledger.get("local")["done"])
            self.assertTrue(astra_sync.Sync(session.args, session.folder).recover_trusted_local())
            self.assertIsNone(session.ledger.get("local"))
        self.assertEqual((lab.a / "note.txt").read_bytes(), b"new")
        self.assertEqual(list(lab.a.glob(".astra-sync-*")), [])

    def test_descendant_proof_crash_keeps_journal_bound_to_old_trusted_head(self):
        lab = self.lab
        (lab.b / "note.txt").write_bytes(b"new")
        accepted = lab.invoke(lab.b)["commit"]
        lab.interrupt_operation("rename", "old")
        (lab.b / "later.txt").write_bytes(b"later")
        lab.invoke(lab.b)
        note = lab.a / "note.txt"
        self.assertFalse(note.exists())
        with lab.session(lab.a) as (session, api):
            worker = astra_sync.Sync(session.args, session.folder)
            original = worker.check_history

            def crash_after_proof():
                self.assertTrue(original())
                self.assertEqual(session.ledger.get("trusted_head"), accepted)
                raise SystemExit(67)

            with patch.object(worker, "recover_trusted_local", return_value=False), patch.object(
                worker, "check_history", side_effect=crash_after_proof
            ), self.assertRaises(SystemExit):
                worker.once(api)
            self.assertEqual(session.ledger.get("local")["revision"], accepted)
        with lab.session(lab.a) as (session, _):
            def stop():
                raise Paused

            with self.assertRaises(Paused):
                astra_sync.Sync(session.args, session.folder, checkpoint=stop).once(None)
        self.assertEqual(note.read_bytes(), b"base")
        self.assertEqual(list(lab.a.glob(".astra-sync-*")), [])
        self.assertFalse((lab.a / "later.txt").exists())
        self.assertEqual(lab.invoke(lab.a)["downloaded"], 2)
        self.assertEqual(note.read_bytes(), b"new")

    def test_offline_recovery_preserves_new_local_edit_and_rejects_legacy_journal(self):
        lab = self.lab
        (lab.b / "note.txt").write_bytes(b"new")
        lab.invoke(lab.b)
        lab.interrupt_operation("rename", "old")
        note = lab.a / "note.txt"
        note.write_bytes(b"racing edit")
        with lab.session(lab.a) as (session, _):
            worker = astra_sync.Sync(session.args, session.folder)
            self.assertTrue(worker.recover_trusted_local())
            self.assertIsNone(session.ledger.get("local"))
        self.assertEqual(note.read_bytes(), b"racing edit")

        lab.interrupt_operation("rename", "old")
        stage, = lab.a.glob(".astra-sync-*")
        self.assertEqual((stage / "old").read_bytes(), b"racing edit")
        with lab.session(lab.a) as (session, api):
            job = session.ledger.get("local")
            revision = job["revision"]
            job.pop("revision")
            with session.ledger.db:
                session.ledger.put("local", job)
            worker = astra_sync.Sync(session.args, session.folder)
            self.assertFalse(worker.recover_trusted_local())
            self.assertTrue(stage.exists())
            with session.ledger.db:
                session.ledger.put("local", dict(job, revision=revision))
                session.ledger.put("trusted_head", None)
            self.assertFalse(worker.recover_trusted_local())
            with self.assertRaises(astra_sync.HistoryChanged):
                worker.once(api)
        self.assertTrue(stage.exists())
        self.assertEqual((stage / "old").read_bytes(), b"racing edit")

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
