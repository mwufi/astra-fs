"""Exercise deletion review in the packaged offline worker on a loopback gateway."""

import contextlib
import os
from pathlib import Path
import sys
import threading
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_offline
from bridges.cloud.origin import Origin


class DeleteReview(unittest.TestCase):
    def setUp(self):
        self.mac = test_offline.Offline()
        self.addCleanup(self.mac.doCleanups)
        self.mac.setUp()
        self.lab = self.mac.lab
        with self.mac.helper(reviewDeletes=True) as proc:
            self.key = self.mac.wait(proc)["key"]
        self.note = self.mac.folder / "note.txt"

    def resume(self, phase, **options):
        with self.mac.helper(commit=self.lab.api.head("shots"), resumeKey=self.key,
                             reviewDeletes=True, **options) as proc:
            return self.mac.wait(proc, phase)

    def review_remote(self):
        self.note.unlink()
        review = self.resume("review")
        self.assertEqual(review["sampleThere"], ["note.txt"])
        return review

    @contextlib.contextmanager
    def pending_delete(self, review, *, lose_ack=False):
        # The worker has checked local absence and sent the request. Hold it
        # just before the real gateway checks the branch and publishes.
        entered, release = threading.Event(), threading.Event()
        original = Origin.apply

        def delayed(origin, spec, actor):
            if spec.branch == "shots" and spec.base == review["commit"] and any(
                op["op"] == "delete" and op["path"] == "work/note.txt" for op in spec.ops
            ):
                entered.set()
                if not release.wait(15):
                    raise TimeoutError("delete request not released")
                if lose_ack:
                    original(origin, spec, actor)
                    raise BrokenPipeError("lost reply after publication")
            return original(origin, spec, actor)

        with patch.object(Origin, "apply", delayed), self.mac.helper(
            commit=review["commit"], resumeKey=self.key, reviewDeletes=True,
            approvedDeletes=review["reviewKey"],
        ) as proc:
            try:
                self.assertTrue(entered.wait(10), "worker did not issue the reviewed delete")
                yield proc, release
            finally:
                release.set()

    def test_changed_limit_requires_fresh_review_for_identical_paths(self):
        old = self.review_remote()
        new = self.resume("review", approvedDeletes=old["reviewKey"], fileLimit=0)
        self.assertEqual(new["commit"], old["commit"])
        self.assertEqual(new["sampleThere"], old["sampleThere"])
        self.assertNotEqual(new["reviewKey"], old["reviewKey"])
        self.assertIn("work/note.txt", self.lab.paths())
        self.resume("ready", approvedDeletes=new["reviewKey"], fileLimit=0)
        self.assertNotIn("work/note.txt", self.lab.paths())

    def test_peer_publication_during_remote_delete_requires_fresh_review(self):
        old = self.review_remote()
        with self.pending_delete(old) as (proc, release):
            (self.lab.a / "peer.txt").write_bytes(b"new peer file")
            head = self.lab.invoke(self.lab.a)["commit"]
            release.set()
            new = self.mac.wait(proc, "review")
        self.assertEqual(new["commit"], head)
        self.assertEqual(new["sampleThere"], old["sampleThere"])
        self.assertNotEqual(new["reviewKey"], old["reviewKey"])
        self.assertEqual(self.lab.api.head("shots"), head)
        self.assertIn("work/note.txt", self.lab.paths())
        self.assertFalse((self.note.parent / "peer.txt").exists())

    def test_peer_edit_while_remote_delete_is_in_flight_wins(self):
        old = self.review_remote()
        with self.pending_delete(old) as (proc, release):
            (self.lab.a / "note.txt").write_bytes(b"peer update")
            head = self.lab.invoke(self.lab.a)["commit"]
            release.set()
            state = self.mac.wait(proc)
        self.assertEqual(state["commit"], head)
        self.assertEqual(self.note.read_bytes(), b"peer update")

    def test_lost_delete_reply_cannot_reverse_approval_to_local_recreation(self):
        old = self.review_remote()
        with self.pending_delete(old, lose_ack=True) as (proc, release):
            self.note.write_bytes(b"base")
            release.set()
            new = self.mac.wait(proc, "review")
        self.assertEqual((new["sampleThere"], new["sampleHere"]), ([], ["note.txt"]))
        self.assertNotEqual(new["reviewKey"], old["reviewKey"])
        self.assertNotIn("work/note.txt", self.lab.paths())
        self.assertEqual(self.note.read_bytes(), b"base")

    def test_local_recreation_during_remote_delete_survives_restart(self):
        old = self.review_remote()
        with self.pending_delete(old) as (proc, release):
            self.note.write_bytes(b"recreated while deleting")
            release.set()
            self.mac.wait(proc)
        self.assertEqual(self.note.read_bytes(), b"recreated while deleting")
        self.resume("ready")
        self.lab.invoke(self.lab.b)
        self.assertEqual((self.lab.b / "note.txt").read_bytes(), b"recreated while deleting")

    def test_changed_replacement_survives_local_delete_approval(self):
        (self.lab.a / "note.txt").unlink()
        self.lab.invoke(self.lab.a)
        review = self.resume("review")
        self.assertEqual(review["sampleHere"], ["note.txt"])
        stamp = self.note.stat()
        saved = self.note.with_name(".save")
        saved.write_bytes(b"edit")
        os.utime(saved, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        saved.replace(self.note)
        self.resume("ready", approvedDeletes=review["reviewKey"])
        self.assertEqual(self.note.read_bytes(), b"edit")
        self.lab.invoke(self.lab.a)
        self.assertEqual((self.lab.a / "note.txt").read_bytes(), b"edit")

    def test_case_and_unicode_aliases_after_review_block_deletion(self):
        name = "Café.txt"
        (self.lab.a / name).write_bytes(b"original")
        self.lab.invoke(self.lab.a)
        self.resume("ready")
        local = self.note.with_name(name)
        local.unlink()
        review = self.resume("review")
        self.assertEqual(review["sampleThere"], [name])
        for alias in ("café.txt", "Cafe\u0301.txt"):
            with self.subTest(alias=alias):
                replacement = local.with_name(alias)
                replacement.write_bytes(b"new content")
                self.resume("blocked", approvedDeletes=review["reviewKey"])
                self.assertEqual(replacement.read_bytes(), b"new content")
                self.assertEqual(self.lab.api.head("shots"), review["commit"])
                self.assertIn("work/" + name, self.lab.paths())
                replacement.unlink()


if __name__ == "__main__":
    unittest.main(verbosity=2)
