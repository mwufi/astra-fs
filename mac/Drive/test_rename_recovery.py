"""Exercise rename recovery against a real v1 store without sockets or mounts."""

import contextlib
import errno
import socket
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path[:0] = [str(HERE), str(ROOT / "scripts"), str(ROOT)]
import astra
from filesystem import FileSystem

from bridges.cloud.origin import NamespaceEdit, Origin, Patch


class Local:
    origin = token = "in-process"
    subtree = None

    def __init__(self, store):
        self.store = store
        self.unanswered = None

    def can_write(self, branch, path):
        return branch == "main"

    def close(self):
        pass

    def head(self, ref):
        return self.store.resolve(ref)

    def tree(self, ref):
        return self.store.tree(ref)

    def read(self, pin, path, stream, size, offset, length):
        with self.store.view(pin) as view:
            stream.write(view.read(path, offset, length))

    def json(self, route, body=None, **kwargs):
        if route == "access":
            return {"branch": "*", "subtree": None, "max_upload": 8 << 20, "patch_max": 4 << 20}
        if route.startswith("log?"):
            query = parse_qs(urlsplit(route).query)
            return {"commits": self.store.log(query["ref"][0], int(query["limit"][0]))}
        if route == "patch":
            pin, _ = self.store.patch(Patch.parse(body), self, 8 << 20)
            return {"commit": pin}
        if route == "apply":
            if self.unanswered:
                send, self.unanswered = self.unanswered, None
                send(body)
                raise astra.Interrupted("lost response")
            return {"commit": self.store.apply(NamespaceEdit.parse(body), self)}
        raise AssertionError(route)


class RenameRecovery(unittest.TestCase):
    def setUp(self):
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(
            patch.object(socket, "socket", side_effect=AssertionError("network"))
        )
        folder = Path(self.stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        self.journal = folder / "journal"
        self.store = self.stack.enter_context(contextlib.closing(Origin(folder / "objects")))
        seed = folder / "seed"
        (seed / "cuts").mkdir(parents=True)
        (seed / "cuts/old").write_bytes(b"first")
        (seed / "replace").write_bytes(b"other")
        (seed / "same").write_bytes(b"first")
        self.base = self.store.repo.push("main", seed).id
        self.api = Local(self.store)
        self.stack.enter_context(
            patch.object(astra.Gateway, "session", return_value=Local(self.store))
        )
        self.mountless_open()
        self.cuts = self.fs.lookup(1, "cuts")
        self.ino = self.fs.lookup(self.cuts, "old")

    def mountless_open(self):
        self.fs = self.stack.enter_context(
            contextlib.closing(FileSystem(self.api, "main", self.journal, delay=0))
        )

    def apply(self, *ops):
        self.api.json(
            "apply",
            {
                "base": self.api.head("main"),
                "branch": "main",
                "message": "peer update",
                "ops": list(ops),
            },
        )

    def lose(self, target="new", *, dirty=True, send=None):
        if dirty:
            self.fs.write(self.ino, 0, b"local")
        self.api.unanswered = send or (lambda body: self.api.json("apply", body))
        with self.assertRaises(OSError) as failure:
            self.fs.rename(self.cuts, "old", 1, target)
        self.assertEqual(failure.exception.errno, errno.ENETDOWN)
        self.fs.write(self.ino, 0, b"later")

    def conflict(self):
        before = self.api.head("main")
        self.fs.refresh()
        self.assertEqual(self.fs.status()["conflicts"], 1)
        self.assertEqual(self.fs.status()["pending"], 1)
        self.assertEqual(self.fs.read(self.ino, 0, 5), b"later")
        self.assertIn("conflict", self.fs.nodes[self.ino].path)
        self.assertEqual(self.api.head("main"), before)

    def test_newer_dirty_generation_restart_and_unrelated_commit(self):
        self.lose("replace")
        self.apply({"op": "mkdir", "path": "unrelated"})
        before = self.api.head("main")
        self.fs.close()
        self.mountless_open()
        self.assertEqual(self.fs.status()["conflicts"], 0)
        self.assertEqual(self.api.head("main"), before)
        self.assertEqual(self.fs.read(self.fs.lookup(1, "replace"), 0, 5), b"later")
        self.assertTrue(self.fs.synchronize())
        self.assertFalse(self.fs.synchronize())
        with self.store.view("main") as view:
            self.assertEqual(view.read("replace", 0, 5), b"later")
            self.assertNotIn("cuts/old", view.entries)
            self.assertIn("unrelated", view.entries)

    def test_late_write_through_clean_source_handle(self):
        self.lose(dirty=False)
        self.fs.refresh()
        self.assertEqual(self.fs.lookup(1, "new"), self.ino)
        self.assertEqual(self.fs.status()["conflicts"], 0)
        self.assertTrue(self.fs.synchronize())
        self.assertEqual(self.fs.read(self.ino, 0, 5), b"later")

    def test_lost_before_send_does_not_replay(self):
        self.lose(send=lambda body: None)
        self.fs.refresh()
        self.assertEqual(self.api.head("main"), self.base)
        self.assertTrue(self.fs.synchronize())
        with self.store.view("main") as view:
            self.assertEqual(view.read("cuts/old", 0, 5), b"later")
            self.assertNotIn("new", view.entries)

    def test_same_move_but_other_author(self):
        self.lose(send=lambda body: self.apply(*body["ops"]))
        self.conflict()

    def test_peer_move_over_equal_dirty_target_never_adopts_my_target_edit(self):
        second = self.fs.lookup(1, "same")
        self.fs.write(second, 0, b"owner")
        self.lose("same", send=lambda body: self.apply(*body["ops"]))
        self.fs.refresh()
        self.assertEqual(self.fs.status()["conflicts"], 2)
        self.assertEqual(self.fs.read(second, 0, 5), b"owner")
        self.assertEqual(self.fs.read(self.fs.lookup(1, "same"), 0, 5), b"first")

    def test_unrelated_direct_winner_keeps_the_original_edit_in_place(self):
        self.lose(send=lambda _: self.apply({"op": "mkdir", "path": "unrelated"}))
        self.fs.refresh()
        self.assertEqual(self.fs.status()["conflicts"], 0)
        self.assertEqual(self.fs.lookup(self.cuts, "old"), self.ino)
        self.assertEqual(self.fs.read(self.ino, 0, 5), b"later")

    def test_matching_message_is_not_proof(self):
        def extra(body):
            body["ops"].append({"op": "mkdir", "path": "unexpected"})
            self.api.json("apply", body)

        self.lose(send=extra)
        self.conflict()

    def test_wrong_parent_cannot_claim_the_move(self):
        def different_base(body):
            self.apply({"op": "mkdir", "path": "unrelated"})
            self.api.json("apply", body | {"base": self.api.head("main")})

        self.lose(send=different_base)
        self.conflict()

    def test_deleted_destination_is_not_recreated(self):
        self.lose()
        self.apply({"op": "delete", "path": "new"})
        self.conflict()
        self.assertNotIn("new", self.fs.paths)

    def test_destination_moved_away_and_restored_is_not_continuous(self):
        self.lose()
        self.apply({"op": "rename", "path": "new", "to": "elsewhere"})
        self.apply({"op": "rename", "path": "elsewhere", "to": "new"})
        self.conflict()

    def test_peer_restored_source_does_not_get_overwritten(self):
        self.lose()
        self.apply({"op": "rename", "path": "new", "to": "cuts/old"})
        self.conflict()
        self.assertEqual(self.fs.read(self.fs.lookup(self.cuts, "old"), 0, 5), b"first")

    def test_peer_replaced_destination(self):
        self.lose()
        self.apply(
            {"op": "delete", "path": "new"}, {"op": "rename", "path": "replace", "to": "new"}
        )
        self.conflict()
        self.assertEqual(self.fs.read(self.fs.lookup(1, "new"), 0, 5), b"other")

    def test_history_gap_cannot_rebind_a_restored_source(self):
        self.lose()
        self.apply({"op": "rename", "path": "new", "to": "cuts/old"})
        for n in range(8):
            self.apply({"op": "mkdir", "path": f"other-{n}"})
        self.conflict()

    def test_target_edited_locally_during_disconnect_keeps_both_generations(self):
        self.lose("replace")
        second = self.fs.lookup(1, "replace")
        self.fs.write(second, 0, b"owner")
        self.fs.refresh()
        self.assertEqual(self.fs.status()["pending"], 2)
        self.assertEqual(self.fs.status()["conflicts"], 2)
        self.assertEqual(self.fs.read(self.ino, 0, 5), b"later")
        self.assertEqual(self.fs.read(second, 0, 5), b"owner")
        self.assertEqual(self.fs.read(self.fs.lookup(1, "replace"), 0, 5), b"first")

    def test_preexisting_dirty_destination_with_same_content_is_not_adopted(self):
        second = self.fs.lookup(1, "same")
        self.fs.write(second, 0, b"owner")
        self.lose("same")
        self.fs.refresh()
        self.assertEqual(self.fs.status()["conflicts"], 2)
        self.assertEqual(self.fs.read(self.ino, 0, 5), b"later")
        self.assertEqual(self.fs.read(second, 0, 5), b"owner")
        self.assertEqual(self.fs.read(self.fs.lookup(1, "same"), 0, 5), b"first")

    def test_lost_followup_tree_keeps_the_subject_inode(self):
        with (
            patch.object(self.api, "tree", side_effect=astra.Interrupted("lost follow-up tree")),
            self.assertRaises(OSError) as lost,
        ):
            self.fs.rename(self.cuts, "old", 1, "new")
        self.assertEqual(lost.exception.errno, errno.ENETDOWN)
        self.fs.refresh()
        self.assertEqual(self.fs.lookup(1, "new"), self.ino)
        self.fs.write(self.ino, 0, b"later")
        self.assertTrue(self.fs.synchronize())
        with self.store.view("main") as view:
            self.assertEqual(view.read("new", 0, 5), b"later")

    def test_disk_failure_preserves_evidence_and_original_journal_name(self):
        self.lose()
        with (
            patch.object(
                self.fs.journal, "save", side_effect=sqlite3.OperationalError("disk full")
            ),
            self.assertRaises(sqlite3.OperationalError),
        ):
            self.fs.refresh()
        self.assertTrue(self.fs.journal.renames(self.api.head("main")))
        self.assertEqual([e.path for e in self.fs.journal.edits()], ["cuts/old"])
        self.fs.close()
        self.mountless_open()
        self.assertEqual(self.fs.read(self.fs.lookup(1, "new"), 0, 5), b"later")

    def test_corrupt_history_does_not_discard_the_wal(self):
        self.lose()
        bad = {"commits": [{"id": self.base, "parents": [], "message": ""}]}
        with patch.object(self.fs.remote, "json", return_value=bad), self.assertRaises(astra.Error):
            self.fs.refresh()
        self.assertTrue(self.fs.journal.renames(self.api.head("main")))
        self.fs.refresh()
        self.assertEqual(self.fs.lookup(1, "new"), self.ino)

    def test_delete_after_recovery_before_publish_is_still_a_conflict(self):
        self.lose()
        self.fs.refresh()
        self.assertEqual(self.fs.lookup(1, "new"), self.ino)
        self.apply({"op": "delete", "path": "new"})
        self.conflict()
        self.assertNotIn("new", self.fs.paths)

    def test_successful_foreground_rename_needs_no_recovery(self):
        self.fs.write(self.ino, 0, b"local")
        self.fs.rename(self.cuts, "old", 1, "new")
        self.assertFalse(self.fs.journal.renames(self.base))
        self.assertEqual(self.fs.lookup(1, "new"), self.ino)
        self.assertTrue(self.fs.synchronize())
        with self.store.view("main") as view:
            self.assertEqual(view.read("new", 0, 5), b"local")


if __name__ == "__main__":
    unittest.main(verbosity=2)
