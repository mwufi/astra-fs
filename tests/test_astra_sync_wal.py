"""Private folder ledger mode changes and interrupted local installs. No gateway."""

import contextlib
import hashlib
import os
import signal
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts import astra_sync as sync


def workspace(root, **options):
    args = sync.arguments([str(root / "work"), "--state-dir", str(root / "state #1?")])
    return sync.workspace(args, "fixture", pipe_token=True, **options)


def interrupted_install(root):
    with workspace(root, local_wal=True) as folder:
        ledger = folder.ledger
        ledger.db.execute("PRAGMA wal_autocheckpoint=0")
        with ledger.db:
            ledger.put("binding", folder.binding)
        link = os.link

        def crash(*args, **kwargs):
            link(*args, **kwargs)
            # The incoming intent is committed, the installation receipt isn't.
            ledger.put("uncommitted", True)
            os.kill(os.getpid(), signal.SIGKILL)

        with patch.object(os, "link", crash):
            folder.install("note", None, {"id": "a" * 64, "size": 5}, lambda out: out.write(b"hello"))


class LedgerTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.state = self.root / "state #1?"
        key = hashlib.sha256(os.fsencode(sync.physical(self.root / "work"))).hexdigest()
        self.main = self.state / (key + ".sqlite3")

    def file(self, suffix):
        return self.main.with_name(self.main.name + suffix)

    def check_mode(self, db, mode):
        self.assertEqual(db.execute("PRAGMA journal_mode").fetchone(), (mode,))
        self.assertEqual(db.execute("PRAGMA synchronous").fetchone(), (2,))
        self.assertEqual(db.execute("PRAGMA quick_check").fetchall(), [("ok",)])

    def test_unsupported_storage_fails_before_sqlite_and_default_still_works(self):
        with patch.object(sync, "_local_apfs", return_value=False), patch.object(sqlite3, "connect") as connect:
            with self.assertRaisesRegex(sync.astra.Error, "APFS"), workspace(self.root, local_wal=True):
                pass
            connect.assert_not_called()
            self.assertFalse(self.main.exists())
        with workspace(self.root) as folder:
            self.check_mode(folder.ledger.db, "delete")

    @unittest.skipUnless(sys.platform == "darwin", "Darwin mount flags")
    def test_reject_nonlocal_readonly_and_unknown_filesystems(self):
        def inspect(fd, result):
            result._obj.fstype, result._obj.flags = kind, flags
            return status

        with sync.directory(None, sync.physical(self.root).parts[1:]) as fd:
            with patch("ctypes.CDLL") as libc:
                libc.return_value.fstatfs64.side_effect = inspect
                for kind, flags, status in ((b"apfs", 0, 0), (b"apfs", 0x1001, 0),
                                            (b"nfs", 0x1000, 0), (b"apfs", 0x1000, -1)):
                    with self.subTest(kind=kind, flags=flags, status=status):
                        self.assertFalse(sync._local_apfs(fd))

    def test_reject_unsafe_files_before_sqlite(self):
        self.state.mkdir(mode=0o700)
        target = self.root / "target"
        target.write_bytes(b"keep")
        target.chmod(0o600)
        with patch.object(sqlite3, "connect") as connect:
            for suffix in (".lock", "", "-wal", "-shm", "-journal"):
                path = self.file(suffix)
                for make in (lambda: path.symlink_to(target), lambda: os.link(target, path),
                             lambda: os.mkfifo(path), lambda: path.touch() or path.chmod(0o644)):
                    with self.subTest(suffix=suffix, make=make):
                        make()
                        with self.assertRaisesRegex(sync.astra.Error, "private sync state"), workspace(self.root):
                            pass
                        path.unlink()
            connect.assert_not_called()
        self.assertEqual(target.read_bytes(), b"keep")

    def test_orphan_journal_is_not_adopted_or_deleted(self):
        self.state.mkdir(mode=0o700)
        for suffix in ("-wal", "-shm", "-journal"):
            path = self.file(suffix)
            path.touch(mode=0o600)
            path.write_bytes(b"keep")
            with self.assertRaisesRegex(sync.astra.Error, "orphaned"), workspace(self.root):
                pass
            self.assertFalse(self.main.exists())
            self.assertEqual(path.read_bytes(), b"keep")
            path.unlink()

    @unittest.skipUnless(sys.platform == "darwin", "local macOS APFS")
    def test_upgrade_live_backup_and_downgrade(self):
        with workspace(self.root) as folder:
            self.check_mode(folder.ledger.db, "delete")
            with folder.ledger.db:
                folder.ledger.put("binding", folder.binding)
                folder.ledger.put("before", 1)
        with workspace(self.root, local_wal=True) as folder:
            ledger = folder.ledger
            self.check_mode(ledger.db, "wal")
            self.assertEqual(ledger.get("before"), 1)
            with self.assertRaisesRegex(sync.astra.Error, "already running"), workspace(self.root):
                pass
            with ledger.db:
                ledger.put("after", 2)
            for suffix in ("", ".lock", "-wal", "-shm"):
                self.assertEqual(self.file(suffix).stat().st_mode & 0o077, 0)
            self.assertGreater(self.file("-wal").stat().st_size, 32)
            # Back up the live connection, including committed WAL frames.
            copy = self.root / "backup"
            with contextlib.closing(sqlite3.connect(copy)) as backup:
                ledger.db.backup(backup)
            with contextlib.closing(sqlite3.connect(copy)) as restored:
                old_reader = sync.Ledger(restored)
                self.assertEqual(old_reader.get("binding"), folder.binding)
                self.assertEqual(old_reader.get("after"), 2)
        # A checkpointed database still has a WAL header, even with no sidecars.
        self.assertFalse(self.file("-wal").exists())
        with patch.object(sync, "_local_apfs", return_value=False), patch.object(sqlite3, "connect") as connect:
            with self.assertRaisesRegex(sync.astra.Error, "APFS"), workspace(self.root):
                pass
            connect.assert_not_called()
        with workspace(self.root) as folder:
            self.check_mode(folder.ledger.db, "delete")
            self.assertEqual(folder.ledger.get("after"), 2)
        self.assertEqual(self.main.read_bytes()[18:20], b"\x01\x01")

    @unittest.skipUnless(sys.platform == "darwin", "local macOS APFS")
    def test_replay_killed_install_in_either_mode(self):
        for wal in (True, False):
            with self.subTest(wal=wal):
                root = self.root / str(wal)
                root.mkdir()
                result = subprocess.run(
                    [sys.executable, "-IB", "-c",
                     "import sys; sys.path.insert(0, sys.argv[1]); import test_astra_sync_wal as t; "
                     "t.interrupted_install(t.Path(sys.argv[2]))", str(Path(__file__).resolve().parent), str(root)],
                    capture_output=True, timeout=15,
                )
                self.assertEqual(result.returncode, -signal.SIGKILL, result.stderr)
                log = next((root / "state #1?").glob("*.sqlite3-wal"))
                self.assertGreater(log.stat().st_size, 32)
                with workspace(root, local_wal=wal) as folder:
                    ledger = folder.ledger
                    self.check_mode(ledger.db, "wal" if wal else "delete")
                    self.assertIsNone(ledger.get("uncommitted"))
                    self.assertIsNone(ledger.get("Fnote"))
                    self.assertEqual(ledger.get("local")["path"], "note")
                    folder.recover()
                    self.assertIsNone(ledger.get("local"))
                    self.assertEqual(ledger.get("Fnote")["sha"], hashlib.sha256(b"hello").hexdigest())
                    self.assertEqual(os.listdir(folder.root), ["note"])
                    self.assertEqual((folder.work / "note").read_bytes(), b"hello")
                with workspace(root) as folder:
                    self.assertEqual(folder.ledger.get("Fnote")["id"], "a" * 64)
                    self.assertIsNone(folder.ledger.get("local"))


if __name__ == "__main__":
    unittest.main()
