"""Exercise writable mount checkpoints without kernel FUSE or a cloud account."""

import errno
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from reference.driftfs import journal
from reference.driftfs.__main__ import recover
from reference.driftfs.mount import Overlay, recovery
from reference.driftfs.repo import Repo


class CheckpointTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        src = root / "src"
        src.mkdir()
        (src / "file").write_bytes(b"initial")
        self.repo = Repo(root / "store")
        self.base = self.repo.push("main", src)
        self.spool = root / "spool"
        self.fs = Overlay(self.base, self.spool)
        self.fh = self.fs.open("/file", os.O_RDWR)
        self.manifest = self.spool / "pending.json"

    def write(self, data=b"working"):
        self.assertEqual(self.fs.write(None, data, 0, self.fh), len(data))

    def sync(self):
        self.assertEqual(self.fs.fsync(None, False, self.fh), 0)

    def saved(self, name="file"):
        with recovery(self.spool) as (base, _, dirty):
            self.assertEqual(base, self.base.id)
            return dirty[name].read_bytes()

    def test_fsync_and_fsyncdir_capture_data_modes_and_names(self):
        self.write()
        self.sync()
        self.fs.mkdir("/dir", 0o750)
        self.fs.rename("/file", "/dir/result")
        self.fs.chmod("/dir/result", 0o751)
        self.write(b"renamed")
        self.assertEqual(self.saved(), b"working")

        dh = self.fs.opendir("/dir")
        self.fs.fsyncdir(None, False, dh)
        self.fs.releasedir(None, dh)
        self.fs.truncate(None, 0, self.fh)
        self.write(b"lost")
        self.fs.rename("/dir/result", "/lost")
        self.fs.unlink("/lost")
        self.fs.release(None, self.fh)
        self.fs.rmdir("/dir")

        # The reference reader and Blood both consume the original manifest format.
        self.repo.fork(self.base.id, "rescue")
        rescued = recover(self.repo, self.spool, "rescue")
        self.assertEqual(rescued.read("dir/result"), b"renamed")
        self.assertEqual(rescued.entry("dir/result")["mode"], 0o751)
        self.assertEqual(self.repo.snapshot().read("file"), b"initial")
        self.assertEqual(self.saved("dir/result"), b"renamed")

    def test_same_size_overwrite_truncate_and_cleanup(self):
        self.write()
        self.sync()
        with patch.object(journal, "_inode_hash", side_effect=AssertionError("rehashed inode")):
            self.sync()
        self.write(b"newdata")
        self.assertEqual(self.saved(), b"working")
        self.assertEqual(self.fs.read(None, 100, 0, self.fh), b"newdata")
        self.sync()
        self.fs.truncate(None, 2, self.fh)
        self.assertEqual(self.fs.read(None, 100, 0, self.fh), b"ne")
        self.assertEqual(self.saved(), b"newdata")
        self.fs.fsync(None, True, self.fh)
        self.assertEqual(self.saved(), b"ne")
        self.assertEqual(len(list(self.spool.glob("inode-*"))), 1)
        self.assertEqual(len(list((self.spool / "checks-v1").iterdir())), 1)

    def test_unlinked_open_inode_survives_another_checkpoint(self):
        self.write()
        self.sync()
        self.fs.unlink("/file")
        dh = self.fs.opendir("/")
        self.fs.fsyncdir("/", False, dh)
        with recovery(self.spool) as (_, entries, dirty):
            self.assertEqual(list(entries), [""])
            self.assertEqual(dirty, {})
        self.assertEqual(self.fs.read(None, 20, 0, self.fh), b"working")
        self.write(b"changed")
        self.fs.release(None, self.fh)
        self.assertFalse(list(self.spool.glob("inode-*")))

    def test_failed_copy_up_preserves_truncated_source(self):
        self.write()
        self.sync()
        with patch("reference.driftfs.mount.copy_prefix", side_effect=OSError(errno.ENOSPC, "full")):
            with self.assertRaises(OSError):
                self.fs.truncate(None, 4, self.fh)
        self.assertEqual(self.saved(), b"working")
        self.assertEqual(self.fs.read(None, 100, 0, self.fh), b"working")
        self.assertEqual(len(list(self.spool.glob("inode-*"))), 1)

    def test_copy_fallback_preserves_untouched_prefix_and_suffix(self):
        self.write()
        self.sync()
        with patch.object(os, "copy_file_range", side_effect=OSError(errno.EXDEV, "no"), create=True):
            self.fs.write(None, b"XYZ", 2, self.fh)
        self.assertEqual(self.fs.read(None, 20, 0, self.fh), b"woXYZng")
        self.assertEqual(self.saved(), b"working")

    def test_previously_synced_data_is_checked_before_publication(self):
        self.write()
        self.sync()
        inode = self.spool / json.loads(self.manifest.read_bytes())["dirty"]["file"]
        inode.write_bytes(b"damaged")
        with self.assertRaisesRegex(OSError, "checksum mismatch"):
            self.fs.finish(lambda *_: self.fail("published corrupt data"))
        self.assertTrue(self.manifest.exists())

    def test_failures_before_atomic_rename_preserve_prior_commit(self):
        self.write()
        self.sync()
        prior = self.manifest.read_bytes()
        self.write(b"changed")
        real_fsync = os.fsync
        for fail_at in range(1, 6):
            # New inode, new receipt, receipt directory, manifest, spool directory.
            # Altering the content generates a different receipt for each trial.
            with self.subTest(fail_at=fail_at):
                self.write(str(fail_at).encode())
                count = 0

                def injected(fd):
                    nonlocal count
                    count += 1
                    if count == fail_at:
                        raise OSError(errno.ENOSPC, "full")
                    real_fsync(fd)

                with patch.object(os, "fsync", side_effect=injected), self.assertRaises(OSError):
                    self.sync()
                self.assertFalse((self.spool / "pending.tmp").exists())
                self.assertEqual(self.manifest.read_bytes(), prior)
                self.assertEqual(self.saved(), b"working")

        with patch.object(os, "replace", side_effect=OSError(errno.ENOSPC, "full")):
            with self.assertRaises(OSError):
                self.sync()
        self.assertEqual(self.saved(), b"working")
        self.write(b"success")
        self.sync()
        self.assertEqual(self.saved(), b"success")
        self.assertEqual(len(list(self.spool.glob("inode-*"))), 1)
        self.assertEqual(len(list((self.spool / "checks-v1").iterdir())), 1)

    def test_post_rename_error_protects_both_generations_on_retry(self):
        self.write()
        self.sync()
        prior = self.manifest.read_bytes()
        self.write(b"changed")
        real_sync = journal._sync_dir

        def inject(directory):
            if directory == self.spool and self.manifest.read_bytes() != prior:
                raise OSError(errno.EIO, "uncertain rename durability")
            real_sync(directory)

        with patch.object(journal, "_sync_dir", side_effect=inject), self.assertRaises(OSError):
            self.sync()
        self.write(b"current")
        self.assertEqual(self.saved(), b"changed")
        self.assertEqual((self.spool / json.loads(prior)["dirty"]["file"]).read_bytes(), b"working")
        self.sync()
        self.assertEqual(self.saved(), b"current")
        self.assertEqual(len(list(self.spool.glob("inode-*"))), 1)

    def test_integrity_lock_and_legacy_manifest(self):
        self.write()
        self.sync()
        with journal.exclusive(self.spool):
            with self.assertRaises(OSError) as caught:
                self.saved()
            self.assertEqual(caught.exception.errno, errno.EBUSY)

        raw = self.manifest.read_bytes()
        info = json.loads(raw)
        data = self.spool / info["dirty"]["file"]
        data.write_bytes(b"damaged")  # Same length.
        with self.assertRaisesRegex(ValueError, "checksum mismatch"):
            self.saved()
        data.write_bytes(b"working")
        info["entries"]["file"]["mode"] ^= 1
        self.manifest.write_text(json.dumps(info))
        with self.assertRaisesRegex(ValueError, "checksum mismatch"):
            self.saved()
        self.manifest.write_bytes(raw)
        old = self.spool.parent / "legacy"
        old.mkdir(0o700)
        (old / data.name).write_bytes(b"working")
        (old / "pending.json").write_bytes(raw)
        with recovery(old) as (_, _, dirty):
            self.assertEqual(dirty["file"].read_bytes(), b"working")

    def test_rejects_symlink_hardlink_and_traversal(self):
        self.write()
        self.sync()
        info = json.loads(self.manifest.read_bytes())
        path = self.spool / info["dirty"]["file"]
        outside = self.spool.parent / "outside"
        os.link(path, outside)
        with self.assertRaises(OSError):
            self.saved()
        path.unlink()
        path.symlink_to(outside)
        with self.assertRaises(OSError):
            self.saved()
        info["dirty"]["file"] = "../outside"
        self.manifest.write_text(json.dumps(info))
        with self.assertRaisesRegex(ValueError, "invalid dirty inode"):
            self.saved()
        self.assertEqual(outside.read_bytes(), b"working")

    def test_publish_failure_keeps_final_checkpoint_and_unrelated_files(self):
        self.write()
        self.sync()
        self.write(b"changed")
        self.fs.release(None, self.fh)

        def fail_publish(entries, dirty):
            self.assertEqual(self.saved(), b"changed")
            raise RuntimeError("conflict")

        with self.assertRaisesRegex(RuntimeError, "conflict"):
            self.fs.finish(fail_publish)
        self.assertEqual(self.saved(), b"changed")
        unrelated = self.spool / "other"
        unrelated.write_bytes(b"owner data")
        self.fs.finish(lambda entries, dirty: None)
        self.assertEqual(list(self.spool.iterdir()), [unrelated])

    def test_read_only_fsync_creates_nothing(self):
        fs = Overlay(self.base)
        fh = fs.open("/file", os.O_RDONLY)
        self.assertEqual(fs.fsync(None, False, fh), 0)
        self.assertEqual(fs.fsyncdir(None, False, fs.opendir("/")), 0)
        self.assertFalse(self.manifest.exists())

    def test_unsealable_timestamp_rejected_before_acknowledgement(self):
        for stamp in (-(1 << 63), (1 << 63) - 1):
            self.fs.utimens(None, (stamp, stamp), self.fh)
            self.sync()
            self.assertEqual(json.loads(self.manifest.read_bytes())["entries"]["file"]["mtime"], stamp)
        for invalid in (-(1 << 63) - 1, 1 << 63):
            with self.assertRaises(OSError) as caught:
                self.fs.utimens(None, (0, invalid), self.fh)
            self.assertEqual(caught.exception.errno, errno.EOVERFLOW)
        self.sync()
        self.assertEqual(self.fs.getattr(None, self.fh)["st_mtime"], (1 << 63) - 1)

    def test_rejects_overlong_names_and_moved_descendants(self):
        parent = ""
        for _ in range(15):
            parent += "/" + "x" * 255
            self.fs.mkdir(parent, 0o755)
        self.fs.mkdir("/incoming", 0o755)
        self.fs.mkdir("/incoming/child", 0o755)
        longest = parent + "/" + "y" * 255
        with self.assertRaises(OSError) as caught:
            self.fs.rename("/incoming", longest)
        self.assertEqual(caught.exception.errno, errno.ENAMETOOLONG)
        self.fs.mkdir(longest, 0o755)
        for path in (longest + "/z", "/" + "é" * 128):
            with self.assertRaises(OSError) as caught:
                self.fs.mkdir(path, 0o755)
            self.assertEqual(caught.exception.errno, errno.ENAMETOOLONG)
        self.sync()
        self.assertIn("incoming/child", json.loads(self.manifest.read_bytes())["entries"])


if __name__ == "__main__":
    unittest.main()
