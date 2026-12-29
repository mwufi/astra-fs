"""Ordered local writes, durability and publication over a disposable loopback store."""

import errno
import random
import sqlite3
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_filesystem import DriveCase

import astra
from journal import EXTENT, PAGE


class OrderedJournal(DriveCase):
    def reopen(self, fs, path):
        fs.close()
        fs.close()
        with self.assertRaises(OSError) as stale:
            fs.lookup(1, path)
        self.assertEqual(stale.exception.errno, errno.ESTALE)
        fresh = self.connect("left")
        self.assertEqual(fresh.status()["pending"], 1)
        return fresh, fresh.lookup(1, path)

    def test_close_releases_the_writer_lock_even_on_storage_error(self):
        fs = self.left
        ino = self.create(fs, "local", b"saved", publish=False)
        fs.fsync(ino)
        with (
            patch.object(fs.journal, "reclaim", side_effect=sqlite3.OperationalError("offline")),
            self.assertRaises(sqlite3.OperationalError),
        ):
            fs.close()
        fs, ino = self.reopen(fs, "local")
        self.assertEqual(fs.read(ino, 0, 10), b"saved")

    def test_cold_writes_pack_locally_and_publish_without_reading_the_source(self):
        fs = self.left
        ino = self.create(fs, "movie", b"x" * (4 * PAGE))
        db = fs.journal.db
        self.assertEqual(db.execute("PRAGMA synchronous").fetchone(), (2,))
        self.assertEqual(db.execute("PRAGMA fullfsync").fetchone(), (1,))
        with patch.object(fs.api, "read", side_effect=AssertionError("remote read")):
            for pos in range(0, 4096, 128):
                fs.write(ino, pos, b"a" * 128)
            fs.write(ino, 3000, b"b" * 1096)
            fs.write(ino, 4096, b"c" * 4096)
            fs.write(ino, PAGE - 1, b"Z\0")
            fs.fsync(ino)
            self.assertFalse(db.in_transaction)
        self.assertEqual(db.execute("SELECT count(*),sum(length(body)) FROM extents").fetchone(),
                         (4, 8194))
        fs, ino = self.reopen(fs, "movie")
        expected = b"a" * 3000 + b"b" * 1096 + b"c" * 4096
        with patch.object(fs.api, "read", side_effect=AssertionError("remote read")):
            self.assertEqual(fs.read(ino, 0, len(expected)), expected)
            self.assertEqual(fs.read(ino, PAGE - 1, 2), b"Z\0")
            with fs.journal.freeze(fs.upload_pages, fs.nodes[ino].edit) as frozen:
                self.assertEqual(list(frozen.patch_parts()),
                                 [(0, expected), (PAGE - 1, b"Z"), (PAGE, b"\0")])
            self.assertTrue(fs.synchronize())
        self.assertEqual(fs.status()["received"], 0)
        self.assertEqual(fs.api.json("meter")["patch_bytes"], 8194)
        self.right.refresh()
        other = self.right.lookup(1, "movie")
        self.assertEqual(self.right.read(other, PAGE - 2, 4), b"xZ\0x")
        self.assertEqual(self.right.read(other, 0, len(expected)), expected)

    def test_overlaps_and_resize_match_a_bytearray_through_restarts(self):
        rng = random.Random(9041)
        fs = self.left
        data = bytearray(rng.randbytes(PAGE * 2 + 1))
        ino = self.create(fs, "edit", data)
        for step in range(100):
            pos = rng.choice([EXTENT - 1, PAGE + 1, rng.randrange(PAGE * 3)])
            if step % 9 == 8:
                fs.setattr(ino, size=pos)
                data = data[:pos].ljust(pos, b"\0")
            else:
                body = rng.randbytes(rng.choice([1, 4096, EXTENT, EXTENT + 19, PAGE + 7]))
                fs.write(ino, pos, body)
                data.extend(bytes(max(0, pos - len(data))))
                data[pos:pos + len(body)] = body
            if step % 25 == 24:
                fs.fsync(ino)
                fs, ino = self.reopen(fs, "edit")
            self.assertEqual(fs.read(ino, 0, 1 << 20), data, step)
        self.assertTrue(fs.synchronize())
        self.right.refresh()
        self.assertEqual(self.right.read(self.right.lookup(1, "edit"), 0, 1 << 20), data)

    def test_ack_retires_only_the_frozen_bytes_even_for_a_new_file(self):
        fs = self.left
        original = b"a" * (PAGE + 1)
        ino = self.create(fs, "work", original, publish=False)
        publish = fs._publish

        def race(frozen, base):
            fs.write(ino, EXTENT - 1, b"123")
            fs.write(ino, len(original), b"tail")
            fs.fsync(ino)
            self.assertEqual(frozen.read(1 << 20), original)
            frozen.seek(0)
            return publish(frozen, base)

        with patch.object(fs, "_publish", race):
            self.assertTrue(fs.synchronize())
        self.right.refresh()
        self.assertEqual(self.right.read(self.right.lookup(1, "work"), 0, 1 << 20), original)
        fs, ino = self.reopen(fs, "work")
        self.assertTrue(fs.synchronize())
        self.assertEqual(fs.api.json("meter")["patch_bytes"], 7)
        self.right.refresh()
        expected = original[:EXTENT - 1] + b"123" + original[EXTENT + 2:] + b"tail"
        self.assertEqual(self.right.read(self.right.lookup(1, "work"), 0, 1 << 20), expected)

    def test_truncate_and_regrow_during_lost_ack_never_restores_the_suffix(self):
        fs = self.left
        ino = self.create(fs, "work", b"x" * PAGE)
        fs.write(ino, EXTENT - 3, b"ABCDEFGH")
        send = fs.remote.json

        def lose(route, *args, **kwargs):
            result = send(route, *args, **kwargs)
            if route == "patch":
                fs.setattr(ino, size=EXTENT)
                fs.setattr(ino, size=PAGE)
                fs.write(ino, EXTENT + 1, b"!")
                fs.fsync(ino)
                raise astra.Interrupted("lost patch receipt")
            return result

        with patch.object(fs.remote, "json", lose), self.assertRaises(astra.Interrupted):
            fs.synchronize()
        fs, ino = self.reopen(fs, "work")
        expected = (b"x" * (EXTENT - 3) + b"ABC\0!").ljust(PAGE, b"\0")
        self.assertEqual(fs.read(ino, 0, PAGE), expected)
        self.assertEqual(fs.status()["conflicts"], 0)
        self.assertTrue(fs.synchronize())
        self.right.refresh()
        self.assertEqual(self.right.read(self.right.lookup(1, "work"), 0, PAGE), expected)

    def test_write_and_ack_failures_leave_the_previous_commit_recoverable(self):
        fs = self.left
        ino = self.create(fs, "work", b"x" * PAGE)
        fs.write(ino, 11, b"local")
        db = fs.journal.db
        db.execute(f"""
            CREATE TEMP TRIGGER full BEFORE INSERT ON extents WHEN NEW.start >= {EXTENT}
            BEGIN SELECT RAISE(ABORT, 'disk full'); END
        """)
        with self.assertRaises(OSError) as error:
            fs.write(ino, 0, b"z" * PAGE)
        self.assertEqual(error.exception.errno, errno.EIO)
        fs.fsync(ino)
        self.assertEqual(fs.read(ino, 11, 5), b"local")
        db.execute("""
            CREATE TEMP TRIGGER failed_ack BEFORE DELETE ON extents
            BEGIN SELECT RAISE(ABORT, 'disk full'); END
        """)
        with self.assertRaises(sqlite3.IntegrityError):
            fs.synchronize()
        self.assertEqual(fs.status()["pending"], 1)
        self.assertEqual(len(list(fs.journal.attempts())), 1)
        fs.write(ino, 16, b"new")
        fs.fsync(ino)
        fs, ino = self.reopen(fs, "work")
        self.assertEqual(fs.read(ino, 11, 8), b"localnew")
        self.assertTrue(fs.synchronize())
        self.assertEqual(fs.api.json("meter")["patch_bytes"], 8)
        self.assertEqual(fs.status()["pending"], 0)

    def test_failed_refresh_after_ack_keeps_bytes_and_a_later_conflict(self):
        fs, peer = self.left, self.right
        ino = self.create(fs, "edit", b"x" * PAGE)
        fs.write(ino, 0, b"first")
        publish = fs._publish

        def concurrent(frozen, base):
            result = publish(frozen, base)
            fs.refresh()
            fs.write(ino, 5, b"second")
            fs.fsync(ino)
            return result

        with (
            patch.object(fs, "_publish", concurrent),
            patch.object(fs, "_index", side_effect=astra.Error("incomplete tree")),
            self.assertRaises(astra.Error),
        ):
            fs.synchronize()
        self.assertEqual(fs.read(ino, 0, 11), b"firstsecond")
        self.assertEqual(fs.status()["pending"], 1)
        self.assertEqual(len(list(fs.journal.attempts())), 1)
        peer.refresh()
        other = peer.lookup(1, "edit")
        self.assertEqual(peer.read(other, 0, 6), b"firstx")
        peer.write(other, 0, b"peer")
        self.assertTrue(peer.synchronize())
        fs.refresh()
        self.assertEqual(fs.status()["conflicts"], 1)
        self.assertEqual(fs.read(ino, 0, 11), b"firstsecond")
        self.assertEqual(fs.read(fs.lookup(1, "edit"), 0, 4), b"peer")
        fs, ino = self.reopen(fs, fs.nodes[ino].path)
        self.assertTrue(fs.synchronize())
        self.assertEqual(fs.read(ino, 0, 11), b"firstsecond")

    def test_replaced_and_unlinked_inodes_cannot_write_to_reused_names(self):
        fs = self.left
        target = self.create(fs, "work", b"old")
        fs.write(target, 0, b"dirty")
        source = self.create(fs, "draft", b"kept", publish=False)
        fs.rename(1, "draft", 1, "work")
        self.assertEqual(source, fs.lookup(1, "work"))
        fs.write(source, 4, b"!")
        fs.fsync(source)
        fs.remove(1, "work")
        fresh = self.create(fs, "work", b"replacement", publish=False)
        for retired in (target, source):
            self.assertNotEqual(fresh, retired)
            for operation, args in [(fs.write, (0, b"lost")), (fs.fsync, ()), (fs.read, (0, 1))]:
                with self.assertRaises(OSError) as error:
                    operation(retired, *args)
                self.assertEqual(error.exception.errno, errno.ESTALE)
        fs, ino = self.reopen(fs, "work")
        self.assertEqual(fs.read(ino, 0, 20), b"replacement")
        self.assertTrue(fs.synchronize())
        self.assertFalse(fs.synchronize())


if __name__ == "__main__":
    unittest.main(verbosity=2)
