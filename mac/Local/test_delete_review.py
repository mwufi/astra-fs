"""Exercise deletion review in the packaged offline worker on a loopback gateway."""

import contextlib
import os
import plistlib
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

    def test_long_unicode_name_stays_visible_in_review(self):
        name = "映" * 65 + ".txt"
        peer = self.lab.a / "production" / ("p" * 128) / name
        peer.parent.mkdir(parents=True)
        peer.write_bytes(b"original")
        self.lab.invoke(self.lab.a)
        self.resume("ready")
        path = peer.relative_to(self.lab.a)
        (self.mac.folder / path).unlink()
        review = self.resume("review")
        self.assertEqual(review["sampleThere"], [str(path)])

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

    def tag(self, path):
        key = "com.apple.metadata:kMDItemFinderComment"
        value = plistlib.dumps("Mac-only edit", fmt=plistlib.FMT_BINARY)
        self.lab.put_xattr(path, key, value)
        self.assertEqual(self.lab.read_xattr(path, key), value)
        return key, value

    def check_review(self, target, comment, expected, **options):
        with self.mac.helper(commit=self.lab.api.head("shots"), resumeKey=self.key,
                             reviewDeletes=True, **options) as proc:
            state = test_offline.receive(proc)
            while state["phase"] in ("starting", "syncing"):
                state = test_offline.receive(proc)
            if state["phase"] == "review":
                self.assertEqual(proc.wait(timeout=10), 0)
        self.assertTrue(target.is_file(), f"removed {target.name} and its Finder comment before review")
        key, value = comment
        self.assertEqual(self.lab.read_xattr(target, key), value)
        self.assertEqual(state["phase"], "review")
        self.assertEqual(state["sampleHere"], sorted(expected))
        self.assertEqual(state["deletesHere"], len(expected))
        return state

    @unittest.skipUnless(sys.platform == "darwin", "local Finder comments")
    def test_new_local_copy_with_same_bytes_needs_fresh_approval(self):
        (self.lab.a / "note.txt").unlink()
        self.lab.invoke(self.lab.a)
        old = self.resume("review")
        self.assertEqual(old["sampleHere"], ["note.txt"])
        saved = self.note.with_name(".save")
        saved.write_bytes(self.note.read_bytes())
        comment = self.tag(saved)
        saved.replace(self.note)
        new = self.check_review(self.note, comment, ["note.txt"], approvedDeletes=old["reviewKey"])
        self.assertNotEqual(new["reviewKey"], old["reviewKey"])

    @unittest.skipUnless(sys.platform == "darwin", "local Finder comments")
    def test_ambiguous_destinations_do_not_hide_local_removal(self):
        comment = self.tag(self.note)
        (self.lab.a / "note.txt").rename(self.lab.a / "alpha")
        (self.lab.a / "beta").write_bytes(self.note.read_bytes())
        self.lab.invoke(self.lab.a)
        self.check_review(self.note, comment, ["note.txt"])

    @unittest.skipUnless(sys.platform == "darwin", "local Finder comments")
    def test_ambiguous_sources_require_review_of_both_local_removals(self):
        (self.lab.a / "zeta").write_bytes(self.note.read_bytes())
        self.lab.invoke(self.lab.a)
        self.resume("ready")
        second = self.note.with_name("zeta")
        comment = self.tag(second)
        (self.lab.a / "note.txt").rename(self.lab.a / "alpha")
        (self.lab.a / "zeta").unlink()
        self.lab.invoke(self.lab.a)
        self.check_review(second, comment, ["note.txt", "zeta"])

    @unittest.skipUnless(sys.platform == "darwin", "local Finder metadata")
    def test_same_inode_metadata_changes_each_require_fresh_approval(self):
        (self.lab.a / "note.txt").unlink()
        self.lab.invoke(self.lab.a)
        review = self.resume("review")
        original = self.note.stat()
        tag = "com.apple.metadata:_kMDItemUserTags"
        label = plistlib.dumps(["paused\n6"], fmt=plistlib.FMT_BINARY)

        def recheck(old):
            self.assertTrue(os.path.samestat(self.note.stat(), original))
            self.assertEqual(self.note.read_bytes(), b"base")
            new = self.resume("review", approvedDeletes=old["reviewKey"])
            self.assertEqual(new["commit"], old["commit"])
            self.assertEqual(new["sampleHere"], ["note.txt"])
            self.assertNotEqual(new["reviewKey"], old["reviewKey"])
            return new

        self.lab.put_xattr(self.note, tag, label)
        review = recheck(review)
        key, comment = self.tag(self.note)
        review = recheck(review)
        self.note.chmod(0o400)
        review = recheck(review)
        self.assertEqual(self.lab.read_xattr(self.note, tag), label)
        self.assertEqual(self.lab.read_xattr(self.note, key), comment)
        self.assertEqual(self.note.stat().st_mode & 0o777, 0o400)
        self.resume("ready", approvedDeletes=review["reviewKey"])
        self.assertFalse(self.note.exists())

    def test_abbreviated_long_paths_with_identical_names_have_distinct_approvals(self):
        name = "映" * 60 + ".mov"
        paths = [Path(side, "a" * 175, "b" * 175, name) for side in ("left", "right")]
        for path in paths:
            self.assertGreater(len(os.fsencode(path)), 512)
            peer = self.lab.a / path
            peer.parent.mkdir(parents=True)
            peer.write_bytes(b"same")
        self.lab.invoke(self.lab.a)
        self.resume("ready")
        left, right = [self.mac.folder / path for path in paths]
        left.unlink()
        old = self.resume("review")
        self.assertEqual(old["sampleThere"], ["…/" + name])
        left.write_bytes(b"same")
        right.unlink()
        new = self.resume("review", approvedDeletes=old["reviewKey"])
        self.assertEqual(new["sampleThere"], old["sampleThere"])
        self.assertEqual(new["commit"], old["commit"])
        self.assertNotEqual(new["reviewKey"], old["reviewKey"])
        self.resume("ready", approvedDeletes=new["reviewKey"])
        self.assertIn("work/" + str(paths[0]), self.lab.paths())
        self.assertNotIn("work/" + str(paths[1]), self.lab.paths())

    @unittest.skipUnless(sys.platform == "darwin", "local Finder comments")
    def test_ambiguous_move_and_conflict_keep_comment_with_edited_copy(self):
        for name in ("duplicate", "edited.txt"):
            (self.lab.a / name).write_bytes(b"base")
        self.lab.invoke(self.lab.a)
        self.resume("ready")
        edited = self.note.with_name("edited.txt")
        edited.write_bytes(b"local edit")
        key, comment = self.tag(edited)
        (self.lab.a / "note.txt").rename(self.lab.a / "moved")
        (self.lab.a / "duplicate").unlink()
        (self.lab.a / "edited.txt").write_bytes(b"peer edit")
        self.lab.invoke(self.lab.a)
        review = self.resume("review")
        self.assertEqual(review["sampleHere"], ["duplicate", "note.txt"])
        self.assertEqual(edited.read_bytes(), b"local edit")
        self.assertFalse(edited.with_name("moved").exists())
        result = self.resume("ready", approvedDeletes=review["reviewKey"])
        self.assertEqual(result["conflicts"], 1)
        copy, = self.mac.folder.glob("*conflict*")
        self.assertEqual(self.lab.read_xattr(copy, key), comment)
        self.assertIsNone(self.lab.read_xattr(edited, key))
        self.assertIsNone(self.lab.read_xattr(edited.with_name("moved"), key))
        self.lab.invoke(self.lab.b)
        for folder in (self.mac.folder, self.lab.b):
            self.assertEqual((folder / copy.name).read_bytes(), b"local edit")
            self.assertEqual((folder / "edited.txt").read_bytes(), b"peer edit")
            self.assertEqual((folder / "moved").read_bytes(), b"base")

    @unittest.skipUnless(sys.platform == "darwin", "local Finder comments")
    def test_comment_on_original_empty_folder_invalidates_approval(self):
        peer = self.lab.a / "takes"
        peer.mkdir()
        self.lab.invoke(self.lab.a)
        self.resume("ready")
        folder = self.mac.folder / "takes"
        peer.rmdir()
        self.lab.invoke(self.lab.a)
        old = self.resume("review")
        self.assertEqual(old["sampleHere"], ["takes"])
        original = folder.stat()
        key, comment = self.tag(folder)
        self.assertTrue(os.path.samestat(original, folder.stat()))
        current = self.resume("review")
        self.assertNotEqual(current["reviewKey"], old["reviewKey"])
        repeated = self.resume("review", approvedDeletes=old["reviewKey"])
        self.assertEqual(repeated["reviewKey"], current["reviewKey"])
        self.assertEqual(self.lab.read_xattr(folder, key), comment)

    @unittest.skipUnless(sys.platform == "darwin", "guarded Mac deletion")
    def test_busy_probe_alone_does_not_invalidate_approval(self):
        (self.lab.a / "note.txt").unlink()
        self.lab.invoke(self.lab.a)
        old = self.resume("review")
        with self.note.open("rb") as reader, self.mac.helper(
            commit=old["commit"], resumeKey=self.key, reviewDeletes=True,
            approvedDeletes=old["reviewKey"],
        ) as proc:
            self.assertEqual(self.mac.wait(proc, "retrying")["busyCount"], 1)
            reader.close()
            self.mac.wait(proc)
        self.assertFalse(self.note.exists())

    @unittest.skipUnless(sys.platform == "darwin", "guarded Mac deletion")
    def test_comment_added_during_busy_delete_needs_review_after_close(self):
        (self.lab.a / "note.txt").unlink()
        self.lab.invoke(self.lab.a)
        old = self.resume("review")
        with self.note.open("rb") as reader, self.mac.helper(
            commit=old["commit"], resumeKey=self.key, reviewDeletes=True,
            approvedDeletes=old["reviewKey"],
        ) as proc:
            busy = self.mac.wait(proc, "retrying")
            self.assertEqual(busy.get("busyCount"), 1)
            key, comment = self.tag(self.note)
            self.assertTrue(os.path.samestat(os.fstat(reader.fileno()), self.note.stat()))
            reader.close()
            current = self.mac.wait(proc, "review")
        self.assertEqual(current["sampleHere"], ["note.txt"])
        self.assertNotEqual(current["reviewKey"], old["reviewKey"])
        self.assertEqual(self.lab.read_xattr(self.note, key), comment)

    def after_work(self, proc):
        for _ in range(8):
            state = test_offline.receive(proc)
            if state["phase"] in ("starting", "syncing", "retrying"):
                continue
            if state["phase"] == "review":
                self.assertEqual(proc.wait(timeout=10), 0)
            return state
        self.fail("No final sync status")

    @unittest.skipUnless(sys.platform == "darwin", "local Finder comments")
    def test_folder_comment_changed_while_remote_delete_in_flight(self):
        peer = self.lab.a / "empty"
        peer.mkdir()
        self.lab.invoke(self.lab.a)
        self.resume("ready")
        peer.rmdir()
        self.lab.invoke(self.lab.a)
        review = self.review_remote()
        self.assertEqual(review["sampleHere"], ["empty"])
        folder = self.mac.folder / "empty"
        with self.pending_delete(review) as (proc, release):
            key, comment = self.tag(folder)
            release.set()
            new = self.after_work(proc)
        self.assertTrue(folder.is_dir(), "lost a folder comment while waiting for the gateway")
        self.assertEqual(new["phase"], "review")
        self.assertEqual(new["sampleHere"], ["empty"])
        self.assertNotEqual(new["reviewKey"], review["reviewKey"])
        self.assertEqual(self.lab.read_xattr(folder, key), comment)

    @contextlib.contextmanager
    def busy_subfolder(self, *, move):
        peer = self.lab.a / "takes"
        peer.mkdir()
        (peer / "clip").write_bytes(b"footage")
        self.lab.invoke(self.lab.a)
        self.resume("ready")
        if move:
            (peer / "clip").rename(self.lab.a / "final")
        else:
            (peer / "clip").unlink()
        peer.rmdir()
        self.lab.invoke(self.lab.a)
        review = self.resume("review")
        self.assertEqual(review["sampleHere"], ["takes"] if move else ["takes", "takes/clip"])
        folder = self.mac.folder / "takes"
        with (folder / "clip").open("rb") as reader, self.mac.helper(
            commit=review["commit"], resumeKey=self.key, reviewDeletes=True,
            approvedDeletes=review["reviewKey"],
        ) as proc:
            self.assertEqual(self.mac.wait(proc, "retrying")["busyCount"], 1)
            yield proc, reader, folder, review

    @unittest.skipUnless(sys.platform == "darwin", "guarded Mac deletion")
    def test_busy_probe_alone_does_not_invalidate_parent_removal(self):
        with self.busy_subfolder(move=False) as (proc, reader, folder, _):
            reader.close()
            self.assertEqual(self.after_work(proc)["phase"], "ready")
        self.assertFalse(folder.exists())

    @unittest.skipUnless(sys.platform == "darwin", "guarded Mac deletion")
    def test_busy_move_alone_does_not_invalidate_parent_removal(self):
        with self.busy_subfolder(move=True) as (proc, reader, folder, _):
            reader.close()
            self.assertEqual(self.after_work(proc)["phase"], "ready")
        self.assertFalse(folder.exists())
        self.assertEqual((self.mac.folder / "final").read_bytes(), b"footage")

    @unittest.skipUnless(sys.platform == "darwin", "local Finder comments")
    def test_busy_move_preserves_review_for_parent_with_new_comment(self):
        # The one-to-one move carries the clip's metadata. Its source folder
        # remains a separately approved removal until the reader closes.
        with self.busy_subfolder(move=True) as (proc, reader, folder, review):
            key, comment = self.tag(folder)
            reader.close()
            new = self.after_work(proc)
        self.assertTrue(folder.is_dir(), "lost a folder comment while waiting for an open child")
        self.assertEqual(new["phase"], "review")
        self.assertIn("takes", new["sampleHere"])
        self.assertNotEqual(new["reviewKey"], review["reviewKey"])
        self.assertEqual(self.lab.read_xattr(folder, key), comment)
        self.assertEqual((self.mac.folder / "final").read_bytes(), b"footage")


if __name__ == "__main__":
    unittest.main(verbosity=2)
