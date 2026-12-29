"""Crash at Darwin exclusive publication and reopen the real folder ledger.

Run python3 -IB tests/test_sync_exclusive.py on local macOS APFS. No gateway.
"""

import errno
import hashlib
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts import astra, astra_sync as sync

NAME = "test note.txt"
OLD, PEER, MINE = b"base", b"peer", b"mine"


def entry(data):
    return {"id": hashlib.sha256(b"version/" + data).hexdigest(), "size": len(data)}


def workspace(root, *, guard=True):
    args = sync.arguments([str(root / "work"), "--state-dir", str(root / "state")])
    return sync.workspace(args, "fixture", pipe_token=True, guard_open_files=guard, local_wal=True)


def install(folder, data=PEER, *, copy=None):
    files, _ = folder.scan(folder.ledger.rows("F"), None)
    folder.install(NAME, files.get(NAME), entry(data), lambda out: out.write(data), copy)


def crash(root, point):
    rename = sync.rename_exclusive

    def boundary(src_fd, name, dst_fd, target):
        if os.fsdecode(name) != "new" or os.fsdecode(target) != NAME:
            raise AssertionError("unexpected publication")
        if point == "before":
            os._exit(66)
        rename(src_fd, name, dst_fd, target)
        os._exit(67)

    with workspace(root) as folder, patch.object(sync, "rename_exclusive", boundary):
        install(folder)
    raise AssertionError("exclusive rename was not reached")


class Paused(Exception):
    pass


@unittest.skipUnless(sys.platform == "darwin", "requires Darwin exclusive rename")
class ExclusiveInstall(unittest.TestCase):
    def seed(self, existing):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.target = self.root / "work" / NAME
        with workspace(self.root, guard=False) as folder:
            with folder.ledger.db:
                folder.ledger.put("binding", folder.binding)
            if existing:
                install(folder, OLD)

    def interrupt(self, point, existing):
        self.seed(existing)
        result = subprocess.run(
            [sys.executable, "-IB", __file__, "--crash", self.root, point],
            capture_output=True, timeout=15,
        )
        self.assertEqual(result.returncode, 66 if point == "before" else 67, result.stderr)
        [stage] = self.target.parent.glob(".astra-sync-*")
        self.assertEqual((stage / "old").exists(), existing)
        if existing:
            self.assertEqual((stage / "old").read_bytes(), OLD)
        # A successful rename consumes the staging name. A hard link would leave it.
        published = point == "after"
        self.assertEqual(self.target.exists(), published)
        self.assertEqual((stage / "new").exists(), not published)
        incoming = self.target if published else stage / "new"
        self.assertEqual(incoming.read_bytes(), PEER)
        self.assertEqual(incoming.stat().st_nlink, 1)
        with workspace(self.root) as folder:
            job = folder.ledger.get("local")
            self.assertIsNotNone(job)
            self.assertFalse(job.get("done"))
            self.assert_baseline(folder, OLD if existing else None)

    def clean(self, folder, data):
        self.assertIsNone(folder.ledger.get("local"))
        self.assertEqual(os.listdir(folder.root), [NAME] if data is not None else [])
        if data is not None:
            self.assertEqual(self.target.read_bytes(), data)
            self.assertEqual(self.target.stat().st_nlink, 1)

    def assert_baseline(self, folder, expected):
        row = folder.ledger.get("F" + NAME)
        if expected is None:
            self.assertIsNone(row)
        else:
            self.assertIsNotNone(row)
            self.assertEqual(row["id"], entry(expected)["id"])
            self.assertEqual(row["sha"], hashlib.sha256(expected).hexdigest())

    def test_native_rename_preserves_both_files_on_collision_and_consumes_source_on_success(self):
        self.seed(True)
        stage = self.root / "stage"
        stage.mkdir()
        new = stage / "new"
        new.write_bytes(PEER)
        original = new.stat()
        with (
            sync.directory(None, sync.physical(stage).parts[1:]) as src,
            workspace(self.root) as folder,
        ):
            with self.assertRaises((FileExistsError, astra.Conflict)):
                sync.rename_exclusive(src, "new", folder.root, NAME)
            self.assertEqual(new.read_bytes(), PEER)
            self.clean(folder, OLD)
            other = self.target.with_name("free name")
            self.assertIsNone(sync.rename_exclusive(src, "new", folder.root, other.name))
            self.assertFalse(new.exists())
            self.assertTrue(os.path.samestat(original, other.stat()))
            self.assertEqual(other.read_bytes(), PEER)

    def test_process_exit_before_or_after_publication(self):
        for existing in (False, True):
            for point in ("before", "after"):
                with self.subTest(existing=existing, point=point):
                    self.interrupt(point, existing)
                    expected = PEER if point == "after" else OLD if existing else None
                    with workspace(self.root) as folder:
                        folder.recover()
                        self.clean(folder, expected)
                        self.assert_baseline(folder, expected)
                    with workspace(self.root) as folder:
                        folder.recover()
                        self.clean(folder, expected)
                        self.assert_baseline(folder, expected)
                        # A peer revert before restart must pull the reverted bytes,
                        # never upload our interrupted installation over the revert.
                        if point == "after":
                            base = folder.ledger.rows("F")
                            files, _ = folder.scan(base, None)
                            plan = sync.Plan(files, {NAME: entry(OLD)}, base, None)
                            self.assertEqual(plan.pull, {NAME})
                            self.assertFalse(plan.conflicts or plan.put or plan.remove_there)

    def test_missing_incoming_name_and_failed_restore_fsync_never_delete_peer(self):
        for point in ("before", "after"):
            with self.subTest(point=point):
                self.interrupt(point, existing=True)
                [stage] = self.target.parent.glob(".astra-sync-*")
                (stage / "new" if point == "before" else self.target).unlink()
                # Recovery relinks the displaced inode, then the parent sync fails.
                # Retrying must accept our extra link despite the change in ctime.
                with workspace(self.root) as folder:
                    error = OSError(errno.EIO, "simulated directory sync failure")
                    with patch.object(os, "fsync", side_effect=error), self.assertRaises(OSError):
                        folder.recover()
                    self.assertEqual(self.target.read_bytes(), OLD)
                    self.assertIsNotNone(folder.ledger.get("local"))
                with workspace(self.root) as folder:
                    folder.recover()
                    self.clean(folder, OLD)
                    self.assert_baseline(folder, OLD)
                    base = folder.ledger.rows("F")
                    files, _ = folder.scan(base, None)
                    plan = sync.Plan(files, {NAME: entry(PEER)}, base, None)
                    self.assertEqual(plan.pull, {NAME})
                    self.assertFalse(plan.remove_there or plan.put or plan.conflicts)

    def test_recovery_retains_foreign_inode_at_staged_new(self):
        # Even identical bytes do not make an unrelated inode ours to unlink.
        for point, data in (("before", PEER), ("after", MINE)):
            with self.subTest(point=point):
                self.interrupt(point, existing=True)
                [stage] = self.target.parent.glob(".astra-sync-*")
                foreign = self.root / "foreign"
                foreign.write_bytes(data)
                original = foreign.stat()
                staged = stage / "new"
                foreign.replace(staged)
                with workspace(self.root) as folder:
                    incoming = folder.ledger.get("local")["incoming"]
                    self.assertNotEqual(sync.identity(original), incoming["stamp"][:2])
                    with self.assertRaises(astra.Error):
                        folder.recover()
                    self.assertTrue(os.path.samestat(original, staged.stat()))
                    self.assertEqual(staged.read_bytes(), data)
                    self.assertIsNotNone(folder.ledger.get("local"))

                    # Once the user rescues the foreign file, recovery can finish.
                    staged.rename(foreign)
                    folder.recover()
                    expected = OLD if point == "before" else PEER
                    self.clean(folder, expected)
                    self.assert_baseline(folder, expected)

    def test_first_parent_fsync_failure_leaves_no_untracked_stage(self):
        self.seed(True)
        with workspace(self.root) as folder:
            parent = os.fstat(folder.root)
            fsync = os.fsync
            failed = False

            def fail_once(fd):
                nonlocal failed
                if not failed and os.path.samestat(parent, os.fstat(fd)):
                    failed = True
                    raise OSError(errno.EIO, "simulated first parent sync failure")
                fsync(fd)

            with patch.object(os, "fsync", fail_once), self.assertRaises(OSError) as raised:
                install(folder)
            self.assertTrue(failed)
            self.assertEqual(raised.exception.errno, errno.EIO)
        with workspace(self.root) as folder:
            folder.recover()
            self.clean(folder, OLD)
            self.assert_baseline(folder, OLD)
            install(folder)
            self.clean(folder, PEER)
            self.assert_baseline(folder, PEER)

    def test_late_save_and_new_peer_version_are_a_conflict(self):
        for existing in (False, True):
            for atomic in (False, True):
                with self.subTest(existing=existing, atomic=atomic):
                    self.interrupt("after", existing)
                    original = self.target.stat()
                    if atomic:
                        save = self.target.with_name("editor")
                        save.write_bytes(MINE)
                        save.replace(self.target)
                    else:
                        self.target.write_bytes(MINE)
                    os.utime(self.target, ns=(original.st_atime_ns, original.st_mtime_ns))
                    with workspace(self.root) as folder:
                        folder.recover()
                        self.clean(folder, MINE)
                        base = folder.ledger.rows("F")
                        files, _ = folder.scan(base, None)
                        self.assertEqual(files[NAME]["sha"], hashlib.sha256(MINE).hexdigest())
                        plan = sync.Plan(files, {NAME: entry(b"next")}, base, None)
                        self.assertEqual(plan.conflicts, {NAME})

    def test_racing_creation_does_not_overwrite_or_claim_the_editor_file(self):
        rename = sync.rename_exclusive

        def race(src_fd, name, dst_fd, target):
            with self.target.open("xb") as writer:
                writer.write(MINE)
            return rename(src_fd, name, dst_fd, target)

        for existing in (False, True):
            with self.subTest(existing=existing):
                self.seed(existing)
                with workspace(self.root) as folder:
                    with (
                        patch.object(sync, "rename_exclusive", race),
                        self.assertRaises((FileExistsError, astra.Conflict)),
                    ):
                        install(folder)
                    self.clean(folder, MINE)
                    base = folder.ledger.rows("F")
                    files, _ = folder.scan(base, None)
                    plan = sync.Plan(files, {NAME: entry(PEER)}, base, None)
                    self.assertEqual(plan.conflicts, {NAME})

    def test_exception_after_publication_completes_recovery_in_finally(self):
        self.seed(True)
        rename = sync.rename_exclusive

        def pause(*args, **kwargs):
            rename(*args, **kwargs)
            raise Paused

        with workspace(self.root) as folder:
            with patch.object(sync, "rename_exclusive", pause), self.assertRaises(Paused):
                install(folder)
            self.clean(folder, PEER)
            self.assert_baseline(folder, PEER)

    def test_unguarded_install_and_conflict_copy_keep_their_existing_paths(self):
        self.seed(False)
        with workspace(self.root, guard=False) as folder, patch.object(
            sync, "rename_exclusive", side_effect=AssertionError("unguarded rename")
        ):
            install(folder, OLD)
        self.target.write_bytes(MINE)
        rename = sync.rename_exclusive

        def incoming_only(src_fd, name, dst_fd, target):
            self.assertEqual((os.fsdecode(name), os.fsdecode(target)), ("new", NAME))
            return rename(src_fd, name, dst_fd, target)

        with workspace(self.root) as folder, patch.object(sync, "rename_exclusive", incoming_only):
            install(folder, copy="saved")
            self.assertEqual(self.target.read_bytes(), PEER)
            self.assertEqual((self.target.parent / "saved").read_bytes(), MINE)
            self.assertEqual(sorted(os.listdir(folder.root)), sorted([NAME, "saved"]))
            self.assertIsNone(folder.ledger.get("local"))


if __name__ == "__main__":
    if len(sys.argv) == 4 and sys.argv[1] == "--crash":
        crash(Path(sys.argv[2]), sys.argv[3])
    unittest.main()
