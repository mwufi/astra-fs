"""Exercise native guarded folder sync and its restart boundary with local files only."""

import contextlib
import errno
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]
import test_astra_sync as peer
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
        self.pin = "c" * 64
        self.args = sync.arguments([str(self.note.parent), "--state-dir", str(root / "state")])
        with self.workspace() as folder:
            with folder.ledger.db:
                folder.ledger.put("binding", folder.binding)
                folder.ledger.put("trusted_head", self.pin)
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
                    worker, "reconcile", side_effect=lambda *, probe: self.replace(folder)
                ) as run:
                    with self.assertRaisesRegex(astra.Interrupted, "open"):
                        worker.once(None)
                    run.assert_called_once_with(probe=False)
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
                if name == "probe" and not writer.closed:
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

    @darwin
    def test_racing_save_during_preflight_is_never_replaced(self):
        with self.workspace(guard_open_files=True) as folder:
            unlink = folder.unlink_idle

            def save(fd, name):
                if name == "probe":
                    tmp = self.note.with_name("save")
                    tmp.write_bytes(b"mine")
                    tmp.replace(self.note)
                unlink(fd, name)

            with patch.object(folder, "unlink_idle", save), self.assertRaises(astra.Conflict):
                folder.install("note", self.local, self.peer, lambda out: self.fail("download"))
            self.assertEqual(self.note.read_bytes(), b"mine")
            self.assertEqual(folder.ledger.rows("F"), self.base)
            self.assertIsNone(folder.ledger.get("local"))

    @darwin
    def test_editor_opened_during_transfer_still_blocks_displacement(self):
        with self.workspace(guard_open_files=True) as folder, contextlib.ExitStack() as stack:
            def download(out):
                stack.enter_context(self.note.open("r+b"))
                out.write(b"peer")

            with self.assertRaises(astra.Interrupted):
                folder.install("note", self.local, self.peer, download)
            self.assertIsNone(folder.ledger.get("local"))
            self.assertEqual(folder.ledger.rows("F"), self.base)
            self.assertEqual(self.note.read_bytes(), b"base")

    @darwin
    def test_same_digest_shortcut_does_not_cache_edit_masked_by_probe(self):
        with self.workspace(guard_open_files=True) as folder:
            unlink = folder.unlink_idle

            def edit_then_unlink(fd, name):
                if name == "probe":
                    with self.note.open("r+b") as writer:
                        self.edit(writer)
                unlink(fd, name)

            with patch.object(folder, "unlink_idle", edit_then_unlink):
                folder.install("note", self.local, self.peer, lambda out: out.write(b"base"))
            base = folder.ledger.rows("F")
            files, _ = folder.scan(base, None)
            self.assertNotEqual(files["note"]["sha"], base["note"]["sha"])
            self.assertEqual(self.note.read_bytes(), b"mine")

    @darwin
    def test_conflicting_edit_while_probing_forces_rescan(self):
        self.note.write_bytes(b"edit")
        with self.workspace(guard_open_files=True) as folder:
            local = folder.scan(self.base, None)[0]["note"]
            unlink = folder.unlink_idle

            def save(fd, name):
                if name == "probe" and self.note.exists():
                    with self.note.open("r+b") as writer:
                        self.edit(writer)
                unlink(fd, name)

            with patch.object(folder, "unlink_idle", save), self.assertRaises(astra.Conflict):
                folder.install("note", local, self.peer, lambda out: out.write(b"peer"), "copy")
            self.assertEqual(self.note.read_bytes(), b"mine")
            self.assertEqual(list(self.note.parent.iterdir()), [self.note])
            self.assertEqual(folder.ledger.rows("F"), self.base)

    def interrupt_probe(self, *, preflight=False):
        code = """
import os, sys
sys.path.insert(0, sys.argv[1])
from scripts import astra_sync as sync
args = sync.arguments(sys.argv[3:])
with sync.workspace(args, "test", pipe_token=True, guard_open_files=True) as folder:
    original = folder.unlink_idle
    def stop(fd, name):
        if name == "probe":
            os._exit(67)
        original(fd, name)
    folder.unlink_idle = stop
    local = folder.scan({}, None)[0]["note"]
    if sys.argv[2] == "True":
        folder.install("note", local, dict(size=4, id="b" * 64), lambda out: out.write(b"peer"))
    else:
        folder.install("note", local)
"""
        result = subprocess.run(
            [sys.executable, "-IB", "-c", code, ROOT, str(preflight), self.note.parent,
             "--state-dir", self.args.state_dir], timeout=10,
        )
        self.assertEqual(result.returncode, 67)
        self.assertEqual(self.note.exists(), preflight)
        [stage] = self.note.parent.glob(".astra-sync-*")
        self.assertTrue((self.note if preflight else stage / "old").samefile(stage / "probe"))
        return stage

    def pause_after_interrupted_probe(self, *, preflight):
        with self.note.open("r+b") as writer:
            self.interrupt_probe(preflight=preflight)
            self.edit(writer)
            with self.workspace(guard_open_files=True, require_binding=True) as folder:
                def stop():
                    raise Paused

                # The real worker checks this pinned branch before recovering
                # a staged local install, even when a pause is already pending.
                api = SimpleNamespace(
                    json=lambda route: {"branch": "main", "subtree": None},
                    tree=lambda ref: {"commit": self.pin, "entries": [{
                        "path": "note", "kind": "file", "content_id": "a" * 64, "size": 4,
                    }]},
                )
                with self.assertRaises(Paused):
                    sync.Sync(self.args, folder, checkpoint=stop).once(api)
                self.assertIsNone(folder.ledger.get("local"))
                self.assertEqual(folder.ledger.rows("F"), self.base)
            self.assertTrue(os.path.samestat(os.fstat(writer.fileno()), self.note.stat()))
        self.assertEqual(self.note.read_bytes(), b"mine")
        self.assertEqual(list(self.note.parent.iterdir()), [self.note])

    @darwin
    def test_pause_after_restart_restores_interrupted_probe_and_edit(self):
        self.pause_after_interrupted_probe(preflight=False)

    @darwin
    def test_pending_pause_recovers_interrupted_preflight_and_edit(self):
        self.pause_after_interrupted_probe(preflight=True)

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


@darwin
class GuardedPeers(unittest.TestCase):
    def setUp(self):
        self.lab = peer.SyncTest()
        self.addCleanup(self.lab.doCleanups)
        self.lab.setUp()
        self.lab.seed()
        self.local = self.lab.a / "note.txt"
        self.remote = self.lab.b / "note.txt"

    @contextlib.contextmanager
    def session(self):
        with patch.dict(os.environ, self.lab.env):
            args = sync.arguments([str(self.lab.a), *self.lab.options])
            with sync.workspace(args, self.lab.api.origin, guard_open_files=True) as folder:
                yield sync.Sync(args, folder)

    def test_large_replacement_waits_without_ranges_and_other_paths_sync(self):
        data = bytes(astra.BLOCK + 4096)
        self.remote.write_bytes(data)
        (self.lab.b / "z-later").write_bytes(b"later")
        self.lab.invoke(self.lab.b)
        (self.lab.a / "upload").write_bytes(b"local")
        with self.session() as worker:
            before = self.lab.meter()
            base = worker.ledger.get("Fnote.txt")
            original = self.local.stat()
            with self.local.open("rb"):
                for index in range(3):
                    result = worker.once(self.lab.api)
                    self.assertEqual(result["skipped"], ["note.txt"])
                    self.assertEqual(result["downloaded"], int(index == 0))
                    self.assertEqual(result["uploaded"], int(index == 0))
                    self.assertEqual(worker.ledger.get("Fnote.txt"), base)
                    self.assertIsNone(worker.ledger.get("local"))
                    self.assertEqual(self.local.read_bytes(), b"base")
                    st = self.local.stat()
                    self.assertEqual(sync.stamp(st)[:4], sync.stamp(original)[:4])
                    self.assertEqual((st.st_mode, st.st_nlink), (original.st_mode, 1))
                self.assertEqual((self.lab.a / "z-later").read_bytes(), b"later")
                self.assertIn("work/upload", self.lab.paths())
                busy = self.lab.meter()
                self.assertEqual(busy["file_bytes"] - before["file_bytes"], 5)
                self.assertEqual(busy["ranges"] - before["ranges"], 1)
            result = worker.once(self.lab.api)
            self.assertEqual(result["skipped"], [])
            self.assertEqual(result["downloaded"], 1)
            self.assertEqual(self.local.read_bytes(), data)
            self.assertEqual(self.lab.meter()["file_bytes"] - busy["file_bytes"], len(data))

    def test_dirty_writer_does_not_publish_partial_conflict(self):
        self.remote.write_bytes(b"peer")
        self.lab.invoke(self.lab.b)
        with self.session() as worker:
            with self.local.open("r+b") as writer:
                os.pwrite(writer.fileno(), b"edit", 0)
                before = self.lab.meter()
                result = worker.once(self.lab.api)
                self.assertEqual(result["skipped"], ["note.txt"])
                self.assertEqual(result["deferred_conflicts"], ["note.txt"])
                self.assertEqual(result["conflicts"], [])
                self.assertEqual(self.lab.meter(), before)
                GuardTests.edit(writer)
            result = worker.once(self.lab.api)
            [copy] = result["conflicts"]
            self.assertEqual((self.lab.a / copy).read_bytes(), b"mine")
            self.assertEqual(self.local.read_bytes(), b"peer")

    def test_busy_delete_preserves_ancestors_and_allows_other_deletes(self):
        path = self.lab.b / "folder" / "busy"
        path.parent.mkdir()
        path.write_bytes(b"held")
        self.lab.invoke(self.lab.b)
        self.lab.invoke(self.lab.a)
        path.unlink()
        path.parent.rmdir()
        self.remote.unlink()
        self.lab.invoke(self.lab.b)
        held = self.lab.a / "folder" / "busy"
        with self.session() as worker:
            with held.open("rb"):
                result = worker.once(self.lab.api)
                self.assertEqual(result["skipped"], ["folder/busy"])
                self.assertEqual(result["deleted_local"], 1)
                self.assertFalse(self.local.exists())
                self.assertEqual(held.read_bytes(), b"held")
            self.assertEqual(worker.once(self.lab.api)["deleted_local"], 2)
            self.assertFalse(held.parent.exists())

    def test_deferred_move_cleanup_keeps_baseline_and_counts(self):
        self.remote.rename(self.remote.with_name("moved"))
        self.lab.invoke(self.lab.b)
        with self.session() as worker:
            with self.local.open("rb"):
                result = worker.once(self.lab.api)
                self.assertEqual(result["skipped"], ["note.txt"])
                self.assertEqual((result["deleted_local"], result["renamed"]), (0, 1))
                self.assertIsNotNone(worker.ledger.get("Fnote.txt"))
                self.assertEqual((self.lab.a / "moved").read_bytes(), b"base")
            worker.once(self.lab.api)
            self.assertFalse(self.local.exists())
            self.assertEqual((self.lab.a / "moved").read_bytes(), b"base")

    def test_busy_final_cleanup_stops_before_claiming_another_journal(self):
        self.remote.write_bytes(b"peer")
        (self.lab.b / "z-later").write_bytes(b"later")
        self.lab.invoke(self.lab.b)
        with self.session() as worker:
            unlink = worker.folder.unlink_idle

            def hold_old(fd, name):
                if name == "old":
                    with astra.regular(name, directory=fd):
                        return unlink(fd, name)
                unlink(fd, name)

            with (
                patch.object(worker.folder, "unlink_idle", hold_old),
                self.assertRaises(astra.Interrupted),
            ):
                worker.once(self.lab.api)
            self.assertEqual(worker.ledger.get("local")["path"], "note.txt")
            self.assertFalse((self.lab.a / "z-later").exists())
            worker.once(self.lab.api)
            self.assertIsNone(worker.ledger.get("local"))
            self.assertEqual((self.lab.a / "z-later").read_bytes(), b"later")

    def test_download_interruption_is_not_a_busy_skip(self):
        self.remote.write_bytes(b"peer")
        self.lab.invoke(self.lab.b)
        with self.session() as worker:
            with patch.object(self.lab.api, "read", side_effect=astra.Interrupted("network")):
                with self.assertRaisesRegex(astra.Interrupted, "network"):
                    worker.once(self.lab.api)
            self.assertEqual(self.local.read_bytes(), b"base")
            self.assertIsNone(worker.ledger.get("local"))


if __name__ == "__main__":
    unittest.main()
