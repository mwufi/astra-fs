"""Exercise native guarded folder sync and its restart boundary with local files only."""

import errno
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from scripts import astra, astra_sync as sync


darwin = unittest.skipUnless(sys.platform == "darwin", "requires Darwin unlinkat")


class Paused(Exception):
    pass


class GuardTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.note = root / "files" / "note"
        self.args = sync.arguments([str(self.note.parent), "--state-dir", str(root / "state")])
        with self.workspace() as folder:
            with folder.ledger.db:
                folder.ledger.put("binding", folder.binding)
            folder.install("note", None, dict(size=4, id="a" * 64), lambda out: out.write(b"base"))
            self.base = folder.ledger.rows("F")
            self.local = folder.scan(self.base, None)[0]["note"]
        self.peer = dict(size=4, id="b" * 64)

    def workspace(self, **options):
        return sync.workspace(self.args, "test", pipe_token=True, **options)

    def replace(self, folder):
        folder.install("note", self.local, self.peer, lambda out: out.write(b"peer"))

    def test_default_does_not_probe(self):
        with (
            patch.object(sync.Folder, "unlink_idle", side_effect=AssertionError),
            self.workspace() as folder,
        ):
            self.replace(folder)
        self.assertEqual(self.note.read_bytes(), b"peer")

    def test_unsupported_platform_refuses_opt_in(self):
        with (
            patch.object(sync.sys, "platform", "linux"),
            self.assertRaisesRegex(astra.Error, "macOS"),
            self.workspace(guard_open_files=True),
        ):
            self.fail("unsupported platform accepted")
        self.assertEqual(self.note.read_bytes(), b"base")

    @darwin
    def test_ignored_or_rejected_flag_fails_closed(self):
        def ignore(fd, name):
            os.unlink(name, dir_fd=fd)

        with (
            patch.object(sync.Folder, "unlink_idle", side_effect=ignore),
            self.assertRaisesRegex(astra.Error, "ignored"),
            self.workspace(guard_open_files=True),
        ):
            self.fail("unsupported flag accepted")
        with patch("ctypes.CDLL") as libc, patch("ctypes.get_errno", return_value=errno.EINVAL):
            libc.return_value.unlinkat.return_value = -1
            with (
                self.assertRaisesRegex(astra.Error, "unsupported"),
                self.workspace(guard_open_files=True),
            ):
                self.fail("unsupported flag accepted")
        with patch.object(os, "link", side_effect=OSError(errno.ENOTSUP, "no hard links")):
            with self.assertRaises(OSError), self.workspace(guard_open_files=True):
                self.fail("missing hard links accepted")
        self.assertEqual(list(self.note.parent.iterdir()), [self.note])
        self.assertEqual(self.note.read_bytes(), b"base")

    @staticmethod
    def edit(writer):
        fd = writer.fileno()
        before = os.fstat(fd)
        os.pwrite(fd, b"mine", 0)
        os.utime(fd, ns=(before.st_atime_ns, before.st_mtime_ns))
        os.fsync(fd)

    @darwin
    def test_late_in_place_write_is_still_visible_and_replanned(self):
        with self.workspace(guard_open_files=True) as folder:
            with self.note.open("r+b") as writer:
                worker = sync.Sync(self.args, folder)
                with patch.object(
                    worker, "reconcile", side_effect=lambda: self.replace(folder)
                ) as run:
                    with self.assertRaisesRegex(astra.Interrupted, "open"):
                        worker.once(None)
                    run.assert_called_once()
                self.assertTrue(os.path.samestat(os.fstat(writer.fileno()), self.note.stat()))
                self.edit(writer)
            self.assertEqual(self.note.read_bytes(), b"mine")
            self.assertEqual(list(self.note.parent.iterdir()), [self.note])
            self.assertIsNone(folder.ledger.get("local"))
            self.assertEqual(folder.ledger.rows("F"), self.base)
            files, _ = folder.scan(self.base, None)
            plan = sync.Plan(files, {"note": self.peer}, self.base, None)
            self.assertEqual(plan.conflicts, {"note"})

    @darwin
    def test_delete_waits_for_reader_then_retries(self):
        with self.workspace(guard_open_files=True) as folder:
            with self.note.open("rb"), self.assertRaisesRegex(astra.Interrupted, "open"):
                folder.install("note", self.local)
            self.assertEqual(self.note.read_bytes(), b"base")
            current = folder.scan(self.base, None)[0]["note"]
            folder.install("note", current)
            self.assertEqual(list(self.note.parent.iterdir()), [])
            self.assertEqual(folder.ledger.rows("F"), {})

    @darwin
    def test_edit_and_close_before_probe_is_still_hashed(self):
        with self.workspace(guard_open_files=True) as folder, self.note.open("r+b") as writer:
            unlink = folder.unlink_idle

            def close_before_unlink(fd, name):
                if name == "probe":
                    self.edit(writer)
                    writer.close()
                unlink(fd, name)

            with (
                patch.object(folder, "unlink_idle", close_before_unlink),
                self.assertRaises(astra.Conflict),
            ):
                self.replace(folder)
            self.assertEqual(self.note.read_bytes(), b"mine")
            self.assertEqual(folder.ledger.rows("F"), self.base)

    def interrupt_probe(self):
        code = """
import os, sys
sys.path.insert(0, sys.argv[1])
from scripts import astra_sync as sync
args = sync.arguments(sys.argv[2:])
with sync.workspace(args, "test", pipe_token=True, guard_open_files=True) as folder:
    original = folder.unlink_idle
    def stop(fd, name):
        if name == "probe":
            os._exit(67)
        original(fd, name)
    folder.unlink_idle = stop
    folder.install("note", folder.scan({}, None)[0]["note"])
"""
        result = subprocess.run([sys.executable, "-IB", "-c", code, ROOT, self.note.parent,
                                 "--state-dir", self.args.state_dir], timeout=10)
        self.assertEqual(result.returncode, 67)
        self.assertFalse(self.note.exists())
        [stage] = self.note.parent.glob(".astra-sync-*")
        self.assertTrue((stage / "old").samefile(stage / "probe"))
        return stage

    @darwin
    def test_pause_after_restart_restores_interrupted_probe_and_edit(self):
        with self.note.open("r+b") as writer:
            self.interrupt_probe()
            self.edit(writer)
            with self.workspace(guard_open_files=True, require_binding=True) as folder:
                def stop():
                    raise Paused

                with self.assertRaises(Paused):
                    sync.Sync(self.args, folder, checkpoint=stop).once(None)
                self.assertIsNone(folder.ledger.get("local"))
                self.assertEqual(folder.ledger.rows("F"), self.base)
            self.assertTrue(os.path.samestat(os.fstat(writer.fileno()), self.note.stat()))
        self.assertEqual(self.note.read_bytes(), b"mine")
        self.assertEqual(list(self.note.parent.iterdir()), [self.note])

    @darwin
    def test_recovery_keeps_unfamiliar_probe(self):
        stage = self.interrupt_probe()
        probe = stage / "probe"
        probe.unlink()
        probe.write_bytes(b"other")
        with self.workspace() as folder, self.assertRaisesRegex(astra.Error, "manual recovery"):
            folder.recover()
        self.assertEqual(probe.read_bytes(), b"other")
        self.assertEqual((stage / "old").read_bytes(), b"base")

    @darwin
    def test_recovery_rechecks_busy_inode_when_another_save_wins_the_name(self):
        with self.note.open("r+b") as writer:
            stage = self.interrupt_probe()
            self.note.write_bytes(b"race")
            # Even an ordinary resume must respect the pending guarded operation.
            with self.workspace() as folder, self.assertRaisesRegex(astra.Interrupted, "open"):
                folder.recover()
            self.edit(writer)
        with self.workspace(guard_open_files=True) as folder, self.assertRaisesRegex(
            astra.Error, "manual recovery"
        ):
            folder.recover()
        self.assertEqual(self.note.read_bytes(), b"race")
        self.assertEqual((stage / "old").read_bytes(), b"mine")

    @darwin
    def test_final_release_retries_if_staged_file_is_opened(self):
        with self.workspace(guard_open_files=True) as folder:
            unlink = folder.unlink_idle

            def hold_last_link(fd, name):
                if name == "old":
                    with astra.regular(name, directory=fd):
                        return unlink(fd, name)
                unlink(fd, name)

            with (
                patch.object(folder, "unlink_idle", hold_last_link),
                self.assertRaises(astra.Interrupted),
            ):
                self.replace(folder)
            self.assertTrue(folder.ledger.get("local")["done"])
            self.assertEqual(self.note.read_bytes(), b"peer")
        with self.workspace(guard_open_files=True) as folder:
            folder.recover()
            self.assertIsNone(folder.ledger.get("local"))
            self.assertEqual(folder.ledger.get("Fnote")["id"], self.peer["id"])
        self.assertEqual(list(self.note.parent.iterdir()), [self.note])


if __name__ == "__main__":
    unittest.main()
