"""Linux live metadata must reflect the current index and unflushed writes."""

import ctypes
import errno
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_astra_live as local
import test_astra_mount as gateway


class Metadata(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.ops = local.connect(Path(tmp.name).resolve())
        self.addCleanup(self.ops.fs.close)
        self.addCleanup(self.ops.close)
        self.refresh("1")

    def refresh(self, revision, name="cli.js"):
        tree = {"commit": revision * 64, "entries": [
            dict(path="work", kind="dir", mode=0o755, mtime=1),
            dict(path="work/café", kind="dir", mode=0o755, mtime=1),
            dict(path=f"work/café/{name}", kind="file", mode=0o755, mtime=1,
                 size=int(revision), content_id=revision * 64),
            dict(path="work/bin", kind="link", target=f"café/{name}", mode=0o777, mtime=1),
        ]}
        local.live.astra.validate_tree(tree)
        fs = self.ops.fs
        fs.remote.head.return_value = tree["commit"]
        fs.remote.tree.return_value = tree
        fs.remote.json.return_value = {"commits": [{"id": tree["commit"], "parents": [fs.pin]}]}
        fs.refresh()

    def error(self, number, fn, *args):
        with self.assertRaises(OSError) as caught:
            fn(*args)
        self.assertEqual(caught.exception.errno, number)

    def test_exact_hits_use_current_index_and_live_attributes(self):
        ops = self.ops
        path = "/work/café/cli.js"
        with patch.object(ops.fs, "lookup", side_effect=AssertionError("component walk")):
            self.assertTrue(stat.S_ISDIR(ops.getattr("/")["st_mode"]))
            self.assertTrue(stat.S_ISLNK(ops.getattr("/work/bin")["st_mode"]))
            self.assertEqual(ops.readlink("/work/bin"), "café/cli.js")
            d = ops.opendir("/work/café")
            self.assertEqual(ops.readdir(None, d), [".", "..", "cli.js"])
            ops.releasedir(None, d)
            h = ops.open(path, os.O_RDWR)
            ops.write(None, b"hello", 0, h)
            row = ops.getattr(path)
            self.assertEqual(row["st_size"], 5)
            self.assertGreater(row["st_mtime"], 1)
            self.assertEqual(ops.getattr(None, h), row)
            ops.release(None, h)

    def test_refresh_replaces_file_and_listing_without_retargeting_handles(self):
        ops = self.ops
        path = "/work/café/cli.js"
        old = ops.getattr(path)["st_ino"]
        h = ops.open(path, os.O_RDONLY)
        d = ops.opendir("/work/café")
        self.refresh("2")
        self.assertNotEqual(ops.getattr(path)["st_ino"], old)
        self.assertEqual(ops.getattr(path)["st_size"], 2)
        self.error(errno.ESTALE, ops.getattr, path, h)
        self.refresh("3", name="main.js")
        self.error(errno.ENOENT, ops.getattr, path)
        self.assertEqual(ops.readdir(None, d), [".", "..", "main.js"])
        self.assertEqual(ops.readlink("/work/bin"), "café/main.js")
        ops.release(None, h)
        ops.releasedir(None, d)

    def test_directory_types_and_inodes_follow_refresh_without_stat_per_child(self):
        ops = self.ops
        d = ops.opendir("/work")
        with patch.object(ops.fs, "getattr", side_effect=AssertionError("child stat")):
            items = ops.dirents(None, d)
        self.assertEqual(items, [
            (".", stat.S_IFDIR, ops.getattr("/work")["st_ino"]),
            ("..", stat.S_IFDIR, ops.getattr("/")["st_ino"]),
            ("bin", stat.S_IFLNK, ops.getattr("/work/bin")["st_ino"]),
            ("café", stat.S_IFDIR, ops.getattr("/work/café")["st_ino"]),
        ])
        ops.releasedir(None, d)
        d = ops.opendir("/work/café")
        self.refresh("2", name="main.js")
        ino = ops.getattr("/work/café/main.js")["st_ino"]
        self.assertEqual(ops.dirents(None, d)[2:], [
            ("main.js", stat.S_IFREG, ino)
        ])
        ops.releasedir(None, d)
        self.error(errno.EBADF, ops.dirents, None, d)

    def test_unicode_fallback_and_path_errors(self):
        ops = self.ops
        self.assertEqual(ops.getattr("/work/cafe\u0301/cli.js"), ops.getattr("/work/café/cli.js"))
        for path in ("work", "//work", "/work/", "/work/.", "/work/../work", "/work/\0"):
            self.error(errno.EINVAL, ops.getattr, path)
        self.error(errno.ENOTDIR, ops.getattr, "/work/bin/child")
        self.error(errno.ENOTDIR, ops.getattr, "/work/café/cli.js/child")
        self.error(errno.ENOENT, ops.getattr, "/work/missing/cli.js")
        self.error(errno.ENAMETOOLONG, ops.getattr, "/work/" + "é" * 128)
        self.error(errno.EILSEQ, ops.getattr, "/work/\udcff")
        ops.fs.close()
        self.error(errno.ESTALE, ops.getattr, "/work/café/cli.js")

    def test_scope_and_read_only_modes_still_apply(self):
        ops = self.ops
        path = "/work/café/cli.js"
        ops.fs.scope = "elsewhere"
        self.assertFalse(ops.getattr(path)["st_mode"] & 0o222)
        self.error(errno.EACCES, ops.open, path, os.O_WRONLY)
        ops.fs.scope = "work"
        self.assertEqual(ops.getattr(path)["st_mode"], stat.S_IFREG | 0o755)
        ops.fs.writable = False
        self.assertFalse(ops.getattr(path)["st_mode"] & 0o222)
        self.error(errno.EROFS, ops.open, path, os.O_WRONLY)

    def fuse_bridge(self):
        with patch.dict(os.environ, FUSE_LIBRARY_NAME="fuse3"):
            import mfusepy
            with patch.object(mfusepy.FUSE, "__init__", autospec=True, return_value=None) as init:
                local.live.serve(self.ops, Path("unused"))
        bridge = init.call_args.args[0]
        bridge.encoding, bridge.errors = "utf-8", "strict"
        return mfusepy, bridge

    @unittest.skipUnless(os.getenv("DRIFT_TEST_FUSE") == "1", "requires Linux mfusepy")
    def test_only_read_only_commits_cache_kernel_metadata(self):
        with patch.dict(os.environ, FUSE_LIBRARY_NAME="fuse3"):
            import mfusepy
            for writable, pinned, ttl in ((True, False, 0), (False, False, 0), (False, True, 60)):
                self.ops.fs.writable, self.ops.fs.pinned = writable, pinned
                with patch.object(mfusepy.FUSE, "__init__", return_value=None) as init:
                    local.live.serve(self.ops, Path("unused"))
                options = init.call_args.kwargs
                self.assertEqual(options["ro"], not writable)
                self.assertFalse(options.get("allow_other"))
                for key in ("direct_io", "default_permissions", "nosuid", "nodev", "noexec"):
                    self.assertTrue(options[key], key)
                for key in ("attr_timeout", "entry_timeout", "negative_timeout"):
                    self.assertEqual(options[key], ttl, key)

    @unittest.skipUnless(os.getenv("DRIFT_TEST_FUSE") == "1", "requires Linux mfusepy")
    def test_fixed_image_mount_needs_no_directory_index(self):
        from types import SimpleNamespace

        attrs = self.ops.getattr("/work")
        calls = []

        def stat_root(name, fh):
            calls.append((name, fh))
            return attrs

        image = SimpleNamespace(fs=SimpleNamespace(writable=True), getattr=stat_root)
        with patch.object(self, "ops", image):
            mfusepy, bridge = self.fuse_bridge()
        for _ in range(2):
            returned = mfusepy.c_stat()
            bridge.getattr_fuse_3(b"/", ctypes.pointer(returned), None)
            self.assertEqual(returned.st_ino, attrs["st_ino"])
        self.assertEqual(calls, [("/", None), ("/", None)])

    @unittest.skipUnless(os.getenv("DRIFT_TEST_FUSE") == "1", "requires Linux mfusepy")
    def test_directory_stat_rechecks_live_node_and_permissions(self):
        mfusepy, bridge = self.fuse_bridge()
        ops = self.ops
        fs = ops.fs
        path = "/work/café"

        def read():
            result = mfusepy.c_stat()
            bridge.getattr_fuse_3(path.encode(), ctypes.pointer(result), None)
            return result

        with patch.object(ops, "getattr", wraps=ops.getattr) as fetch:
            first = read()
            first.st_mode = 0  # The caller owns its buffer.
            self.assertEqual(read().st_mode, stat.S_IFDIR | 0o755)
            self.assertEqual(fetch.call_count, 1)
        fs.scope = "outside"
        self.assertEqual(read().st_mode, stat.S_IFDIR | 0o555)
        fs.scope = None
        fs.writable = False
        self.assertEqual(read().st_mode, stat.S_IFDIR | 0o555)
        fs.writable = True
        node = fs.nodes[first.st_ino]
        node.mode, node.mtime, node.size = 0o700, 1234567891, 8192
        updated = read()
        self.assertEqual((updated.st_mode, updated.st_size), (stat.S_IFDIR | 0o700, 8192))
        self.assertEqual(updated.st_mtimespec.tv_nsec, 234567891)
        self.refresh("2")
        self.assertEqual(read().st_mode, stat.S_IFDIR | 0o755)
        fs._restore({"commit": "3" * 64, "entries": [fs.entries["work"]]})
        self.error(errno.ENOENT, read)
        self.refresh("4")
        self.assertNotEqual(read().st_ino, first.st_ino)
        fs.close()
        self.error(errno.ESTALE, read)

    @unittest.skipUnless(os.getenv("DRIFT_TEST_FUSE") == "1", "requires Linux mfusepy")
    def test_linux_stat_matches_mfusepy_including_padding_and_nanoseconds(self):
        mfusepy, bridge = self.fuse_bridge()
        fh = self.ops.create("/clock", 0o640)
        self.ops.write(None, b"x", 1024, fh)
        self.ops.utimens(None, (None, -123456789), fh)
        fi = ctypes.pointer(mfusepy.fuse_file_info(fh=fh))
        for path in ("/", "/work", "/work/café/cli.js", "/work/bin", None):
            row = self.ops.getattr(path, fh if path is None else None)
            expected, actual = mfusepy.c_stat(), mfusepy.c_stat()
            mfusepy.set_st_attrs(expected, row, use_ns=True)
            buf = ctypes.pointer(actual)
            ctypes.memset(buf, 0xAA, ctypes.sizeof(actual))
            bridge.getattr_fuse_3(path.encode() if path else None, buf, fi if path is None else None)
            self.assertEqual(bytes(actual), bytes(expected), path)
        self.ops.release(None, fh)


@unittest.skipUnless(os.getenv("DRIFT_TEST_FUSE") == "1", "opt-in Linux FUSE 3 test")
class KernelMetadata(unittest.TestCase):
    def test_scandir_reports_real_inodes_and_dangling_link_type(self):
        lab = gateway.Mount()
        self.addCleanup(lab.doCleanups)
        lab.setUp()
        with lab.kernel() as point:
            lab.client(point, """
directory = point / "work"
directory.mkdir()
(directory / "src").mkdir()
(directory / "index.js").write_bytes(b"ok")
(directory / "bin").symlink_to("absent")
check = unittest.TestCase()
with os.scandir(directory) as entries:
    rows = {e.name: e for e in entries}
check.assertEqual(set(rows), {"bin", "index.js", "src"})
check.assertTrue(rows["src"].is_dir(follow_symlinks=False))
check.assertTrue(rows["index.js"].is_file(follow_symlinks=False))
check.assertTrue(rows["bin"].is_symlink())
for e in rows.values():
    check.assertEqual(e.inode(), os.lstat(e.path).st_ino)
""")


if __name__ == "__main__":
    unittest.main()
