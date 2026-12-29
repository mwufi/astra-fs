"""Inject failures into disposable journal transactions and loopback patch delivery."""

import contextlib
import errno
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_patch_barriers import BASE, CHANGED, connect, live, service


@contextlib.contextmanager
def reject_commit(db):
    """Refuse COMMIT after real statements ran. SQLite can still roll back."""
    def guard(op, name, *args):
        if op == sqlite3.SQLITE_TRANSACTION and name == "COMMIT":
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    db.set_authorizer(guard)
    try:
        yield
    finally:
        # Python 3.10 requires a callable.
        db.set_authorizer(lambda *args: sqlite3.SQLITE_OK)


class Pressure(unittest.TestCase):
    def setUp(self):
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.home = Path(self.stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        self.url = self.stack.enter_context(service(self.home, ["writer"], os.getenv("DRIFT_BIN")))
        self.peer = self.stack.enter_context(contextlib.closing(connect(self.home, self.url, "peer")))
        ino = self.peer.create(1, "file", 0o644)
        self.peer.write(ino, 0, BASE)
        self.assertTrue(self.peer.synchronize(force=True))
        self.open()

    def open(self):
        self.fs = self.stack.enter_context(contextlib.closing(connect(self.home, self.url, "writer")))
        self.ops = self.stack.enter_context(contextlib.closing(live.Operations(self.fs)))
        self.fd = self.ops.open("/file", os.O_RDWR)
        self.journal = self.fs.journal

    def save(self, data, offset):
        self.assertEqual(self.ops.write(None, data, offset, self.fd), len(data))
        self.ops.fsync(None, 0, self.fd)

    def reopen(self):
        self.assertFalse(self.journal.db.in_transaction)
        self.assertEqual(self.journal.db.execute("PRAGMA integrity_check").fetchone(), ("ok",))
        self.ops.close()
        self.fs.close()
        self.open()

    def test_failed_local_commit_and_then_failed_intent_never_send(self):
        self.save(b"x" * 2048, 1024)
        first, = self.journal.edits()
        with reject_commit(self.journal.db), self.assertRaises(OSError) as failure:
            self.save(b"x" * 2048, 3072)
        self.assertEqual(failure.exception.errno, errno.EIO)
        self.assertEqual(self.journal.edits(), [first])
        self.assertEqual(self.ops.read(None, len(BASE), 0, self.fd), CHANGED)
        self.ops.fsync(None, 0, self.fd)
        with reject_commit(self.journal.db), self.assertRaises(sqlite3.DatabaseError):
            self.fs.synchronize(force=True)
        self.assertEqual(self.peer.api.head("main"), self.peer.pin)
        self.assertEqual(list(self.journal.attempts()), [])
        self.reopen()
        self.assertEqual(self.ops.read(None, len(BASE), 0, self.fd), CHANGED)
        self.assertTrue(self.fs.synchronize(force=True))
        self.assertEqual(self.peer.api.json("meter")["patches"], 1)

    def test_failed_receipt_commit_retains_intent_and_later_write(self):
        self.save(b"suffix", len(BASE))
        record = self.fs._record

        def reply(attempt, **kwargs):
            if not attempt.commit:
                return record(attempt, **kwargs)
            # Another writer made a durable local change during the RPC.
            self.save(b"next", 0)
            with reject_commit(self.journal.db):
                return record(attempt, **kwargs)

        with patch.object(self.fs, "_record", reply), self.assertRaises(sqlite3.DatabaseError):
            self.fs.synchronize(force=True)
        intent, = self.journal.attempts()
        self.assertIsNone(intent.commit)
        self.assertLess(intent.edit.version, self.journal.edits()[0].version)
        self.assertEqual(self.peer.api.json("meter")["patches"], 1)
        self.reopen()
        self.assertEqual(self.fs.status()["pending"], 1)
        self.assertTrue(self.fs.synchronize(force=True))
        self.peer.refresh()
        ino = self.peer.lookup(1, "file")
        self.assertEqual(self.peer.read(ino, 0, len(BASE) + 6), b"next" + BASE[4:] + b"suffix")
        meter = self.peer.api.json("meter")
        self.assertEqual((meter["patches"], meter["patch_bytes"]), (2, 10))

    def test_failed_settlement_recovers_without_resending(self):
        self.save(b"x" * 4096, 1024)
        acknowledge = self.fs._acknowledge

        def fail(tree, edit):
            with reject_commit(self.journal.db):
                acknowledge(tree, edit)

        with patch.object(self.fs, "_acknowledge", fail), self.assertRaises(sqlite3.DatabaseError):
            self.fs.synchronize(force=True)
        self.assertEqual(self.fs.status()["pending"], 1)
        self.assertEqual(len(list(self.journal.attempts())), 1)
        self.reopen()
        self.assertFalse(self.fs.synchronize(force=True))
        self.assertEqual(self.ops.read(None, len(BASE), 0, self.fd), CHANGED)
        self.assertEqual(self.peer.api.json("meter")["patches"], 1)

    def test_checkpoint_failure_cannot_unsettle_a_committed_patch(self):
        self.check_maintenance_failure("PRAGMA wal_checkpoint")

    def test_failed_empty_queue_probe_does_not_report_publication_failure(self):
        self.check_maintenance_failure("SELECT 1 FROM edits")

    def check_maintenance_failure(self, prefix):
        self.save(b"x" * 4096, 1024)
        reclaim, db = self.journal.reclaim, self.journal.db
        failed = []

        def execute(sql):
            if sql.startswith(prefix):
                failed.append(sql)
                raise sqlite3.OperationalError("disk I/O error")
            return db.execute(sql)

        def checkpoint():
            proxy = Mock(in_transaction=db.in_transaction)
            proxy.execute.side_effect = execute
            with patch.object(self.journal, "db", proxy):
                reclaim()

        with patch.object(self.journal, "reclaim", checkpoint):
            self.assertTrue(self.fs.synchronize(force=True))
        self.assertEqual(len(failed), 1)
        self.assertEqual(self.fs.status()["pending"], 0)
        self.reopen()
        self.assertFalse(self.fs.synchronize(force=True))
        self.assertEqual(self.ops.read(None, len(BASE), 0, self.fd), CHANGED)
        self.assertEqual(self.peer.api.json("meter")["patches"], 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
