"""Exercise the Linux daemon against a loopback gateway without a FUSE mount."""

import errno
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_astra_mount as gateway

PATH = "/work/note.txt"
BODY = b"0123456789"
STAMP = 1_700_000_000_123_456_789


class PeerIdentity(unittest.TestCase):
    def setUp(self):
        self.mount = gateway.Mount()
        self.addCleanup(self.mount.doCleanups)
        self.mount.setUp()
        self.peer = self.mount.connect("peer")
        self.addCleanup(self.peer.close)
        self.peer.mkdir("/work", 0o755)
        self.put()
        self.ops = self.mount.connect()
        self.addCleanup(self.ops.close)

    def put(self):
        peer = self.peer
        handle = peer.create(PATH, 0o640)
        peer.write(None, BODY, 0, handle)
        peer.utimens(None, (None, STAMP), handle)
        peer.release(None, handle)
        self.assertTrue(peer.fs.synchronize(force=True))

    def replace_between_polls(self):
        # The missed commit is the only evidence that the old name went away.
        self.peer.unlink(PATH)
        self.assertEqual(self.mount.lab.paths(), {"work"})
        self.put()
        self.assertNotEqual(self.peer.fs.pin, self.ops.fs.pin)
        self.assertEqual(self.peer.fs.entries[PATH[1:]], self.ops.fs.entries[PATH[1:]])

    def test_clean_reader_stale_even_with_matching_path_and_metadata(self):
        ops = self.ops
        folder = ops.opendir("/work")
        old = ops.open(PATH, os.O_RDONLY)
        inode = ops.getattr(None, old)["st_ino"]
        self.replace_between_polls()
        ops.fs.refresh()
        new = ops.open(PATH, os.O_RDONLY)
        self.assertNotEqual(ops.getattr(None, new)["st_ino"], inode)
        self.mount.denied(errno.ESTALE, ops.getattr, PATH, old)
        self.mount.denied(errno.ESTALE, ops.read, PATH, 1, 0, old)
        self.assertEqual(ops.read(None, 32, 0, new), BODY)
        self.assertEqual(ops.readdir(None, folder), [".", "..", "note.txt"])
        ops.release(None, old)
        ops.release(None, new)
        ops.releasedir(None, folder)

    def test_clean_writer_cannot_queue_bytes_on_replacement(self):
        ops = self.ops
        old = ops.open(PATH, os.O_RDWR)
        self.replace_between_polls()
        ops.fs.refresh()
        self.mount.denied(errno.ESTALE, ops.write, PATH, b"wrong", 0, old)
        self.mount.denied(errno.ESTALE, ops.truncate, None, 0, old)
        ops.flush(None, old)
        ops.release(None, old)
        self.assertEqual(ops.fs.status()["pending"], 0)
        self.assertFalse(ops.fs.synchronize(force=True))
        self.assertEqual(self.mount.lab.api.head("shots"), self.peer.fs.pin)

    def test_drain_before_and_during_refresh_keeps_writer_on_conflict(self):
        ops = self.ops
        old = ops.open(PATH, os.O_RDWR)
        journal = ops.fs.journal
        ops.write(None, b"AB", 1, old)
        self.assertFalse(journal.edits())
        self.replace_between_polls()
        head = ops.fs.remote.head

        def during_poll(ref):
            pin = head(ref)
            self.assertEqual(len(journal.edits()), 1)
            # Another write after the initial drain, before installing the new tree.
            ops.write(None, b"XY", 7, old)
            return pin

        with patch.object(ops.fs.remote, "head", side_effect=during_poll):
            ops.fs.refresh()
        self.assertEqual(ops.fs.status()["pending"], 1)
        self.assertEqual(ops.fs.status()["conflicts"], 1)
        # Check the journal itself before release can drain any missed writes.
        draft = b"0AB3456XY9"
        edit, = journal.edits()
        self.assertIn(" (conflict ", edit.path)
        self.assertEqual(journal.read(ops.fs.pages, edit, 0, len(BODY)), draft)
        self.assertEqual(ops.read(None, 32, 0, old), draft)
        new = ops.open(PATH, os.O_RDONLY)
        self.assertEqual(ops.read(None, 32, 0, new), BODY)
        ops.release(None, old)
        ops.release(None, new)

        sync = gateway.live.Sync(ops.fs)
        sync.thread.start()
        self.assertTrue(sync.finish())
        self.peer.fs.refresh()
        self.assertEqual(self.mount.lab.paths(), {"work", PATH[1:], edit.path})
        for path, expected in [(PATH, BODY), ("/" + edit.path, draft)]:
            reader = self.peer.open(path, os.O_RDONLY)
            self.assertEqual(self.peer.read(None, 32, 0, reader), expected)
            self.peer.release(None, reader)


if __name__ == "__main__":
    unittest.main(verbosity=2)
