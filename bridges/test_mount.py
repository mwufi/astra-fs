"""Exercise the real overlay without needing /dev/fuse or a privileged runner.

Set DRIFT_BIN to the native executable to run the cross-language workflows.
"""

from __future__ import annotations

import contextlib
import errno
import hashlib
import io
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import call, patch

from bridges import mount as bridge
from reference.driftfs.repo import Repo


class FrameTests(unittest.TestCase):
    @staticmethod
    def data(offset, length):
        # This period keeps the first two 4-frame + 1 chunks distinct while
        # exposing off-by-one reads and frame shifts.
        start = offset % 241
        return (bytes(range(241)) * ((start + length) // 241 + 1))[start : start + length]

    def snapshot(self, sizes):
        with patch.object(bridge, "_Stream") as stream:
            reader = stream.return_value
            reader.id = "a" * 64
            # Match the verified reader's real locators. The far-seek test
            # spans GiB, but its data repeats after 241 distinct offsets.
            chunks, locators, offset = [], {}, 0
            for n in sizes:
                key = offset % 241, n
                if key not in locators:
                    block = self.data(offset, n)
                    digest = hashlib.sha256(block).hexdigest()
                    frames = [hashlib.sha256(block[i:i + bridge.FRAME]).hexdigest()
                              for i in range(0, n, bridge.FRAME)] if n > bridge.FRAME else []
                    locators[key] = [digest, n, digest, 0, n, frames]
                chunks.append(locators[key])
                offset += n
            reader.entries = {
                "": {"kind": "dir", "mode": 0o755, "mtime": 0},
                "asset": {"kind": "file", "mode": 0o644, "mtime": 0, "size": offset, "chunks": chunks},
            }
            bridge.check_tree(reader.entries)
            reader.read.side_effect = lambda _, pos, count: self.data(pos, count)
            view = bridge.Snapshot(None, "main")
        self.addCleanup(view.close)
        return view

    def test_unaligned_chunk_uses_one_verified_frame_across_file_grid(self):
        frame = bridge.FRAME
        start = 2 * frame + 8193
        view = self.snapshot([start, 6 * frame])
        for pos in (4 * frame, start + frame + 7, 4 * frame - 2):
            self.assertEqual(view.read("asset", pos, 4096), self.data(pos, 4096))
        view.reader.read.assert_called_once_with("asset", start + frame, frame)

    def test_crossing_short_frames_and_tiny_tail(self):
        frame = bridge.FRAME
        boundary = 3 * frame + 11
        view = self.snapshot([boundary, 5])
        pos = 3 * frame - 7
        self.assertEqual(view.read("asset", pos, 99), self.data(pos, 23))
        self.assertEqual(view.read("asset", boundary, 5), self.data(boundary, 5))
        self.assertEqual(view.read("asset", boundary + 5, 1), b"")
        self.assertEqual(
            view.reader.read.call_args_list,
            [
                call("asset", 2 * frame, frame + 11),
                call("asset", boundary, 5),
            ],
        )

    def test_far_seeks_reuse_index_and_large_reads_stay_batched(self):
        step = 4 * bridge.FRAME + 1
        view = self.snapshot([step] * 8193)
        size = bridge.MAX_READ
        self.assertEqual(view.read("asset", 7, size + 29), self.data(7, size + 29))
        self.assertEqual(
            view.reader.read.call_args_list,
            [
                call("asset", 0, step),
                call("asset", step, step),
                call("asset", 2 * step, bridge.FRAME),
            ],
        )
        self.assertEqual(view._bounds.cache_info().currsize, 1)
        view.reader.read.reset_mock()
        far = 8192 * step
        for pos in (far + 7, step, far):
            self.assertEqual(view.read("asset", pos, 31), self.data(pos, 31))
        view.reader.read.assert_called_once_with("asset", far, bridge.FRAME)
        self.assertEqual(view._bounds.cache_info().misses, 1)
        view.close()
        self.assertEqual(view._bounds.cache_info().currsize, 0)

    def test_identical_verified_frame_at_another_offset_is_reused(self):
        size = bridge.FRAME * 2
        step = size + (-size % 241)
        view = self.snapshot([step, step])
        for pos in (0, step):
            self.assertEqual(view.read("asset", pos, 31), self.data(pos, 31))
        view.reader.read.assert_called_once_with("asset", 0, bridge.FRAME)

    def test_incorrect_frame_never_enters_cache(self):
        view = self.snapshot([3 * bridge.FRAME])
        view.reader.read.side_effect = [bytes(bridge.FRAME), self.data(0, bridge.FRAME)]
        with self.assertRaises(OSError) as error:
            view.read("asset", 0, 31)
        self.assertEqual(error.exception.errno, errno.EIO)
        self.assertEqual(view.read("asset", 0, 31), self.data(0, 31))
        self.assertEqual(view.reader.read.call_count, 2)

    def test_failed_second_chunk_is_retried_without_returning_a_prefix(self):
        boundary = 3 * bridge.FRAME + 11
        view = self.snapshot([boundary, 1])
        view.reader.read.side_effect = [self.data(boundary - 11, 11), OSError(errno.EIO, "bad range"),
                                        self.data(boundary, 1)]
        with self.assertRaises(OSError) as error:
            view.read("asset", boundary - 1, 2)
        self.assertEqual(error.exception.errno, errno.EIO)
        self.assertEqual(view.read("asset", boundary - 1, 2), self.data(boundary - 1, 2))
        self.assertEqual(view.reader.read.call_count, 3)


class BridgeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = self.root / "bucket"
        self.mountpoint = self.root / "mnt"
        self.mountpoint.mkdir()
        self.spool = self.root / "spool"
        self.src = self.root / "src"
        self.src.mkdir()
        self.content = bytes(range(256)) * 600 + b"\0end"
        (self.src / "hello world.bin").write_bytes(self.content)
        (self.src / "keep").write_bytes(b"same")
        (self.src / "--help").write_bytes(b"literal")
        self.repo = Repo(self.store)
        self.initial = self.repo.push("main", self.src)

    def test_pinned_frame_reads_and_eof(self):
        with patch.object(bridge.subprocess, "run") as run:

            def command(args, **kwargs):
                self.assertTrue(kwargs["check"])
                self.assertNotIn("shell", kwargs)
                cmd, *rest = args[3:]
                if cmd == "head":
                    self.assertEqual(rest, ["--", "main"])
                    result = self.initial.id.encode() + b"\n"
                elif cmd == "index":
                    self.assertEqual(rest, [self.initial.id])
                    result = json.dumps(self.initial.entries).encode()
                else:
                    self.assertEqual(cmd, "cat")
                    self.assertEqual(rest[0], "--offset")
                    self.assertEqual(rest[2], "--length")
                    self.assertEqual(rest[4:], ["--", self.initial.id, "hello world.bin"])
                    result = self.initial.read(rest[6], int(rest[1]), int(rest[3]))
                return subprocess.CompletedProcess(args, 0, result)

            run.side_effect = command
            view = bridge.Snapshot(bridge.Engine(__file__, self.store), "main", legacy_reader=True)
            name = "hello world.bin"
            self.assertEqual(view.read(name, 0, 17), self.content[:17])
            self.assertEqual(view.read(name, 22, 100), self.content[22:122])
            self.assertEqual(run.call_count, 3)
            start = bridge.FRAME - 10
            self.assertEqual(view.read(name, start, 20), self.content[start : start + 20])
            self.assertEqual(view.read(name, len(self.content) - 4, 999), b"\0end")
            self.assertEqual(view.read(name, len(self.content), 3), b"")
            self.assertEqual(run.call_count, 4)

    def test_invalid_ranges_and_short_response(self):
        engine = bridge.Engine(__file__, self.store)
        with patch.object(engine, "run", side_effect=[json.dumps(self.initial.entries), b"x"]):
            view = bridge.Snapshot(engine, self.initial.id, legacy_reader=True)
            with self.assertRaises(OSError):
                view.read("keep", -1, 3)
            with self.assertRaises(OSError):
                view.read("keep", 0, 2)
        with self.assertRaises(ValueError):
            bridge.mount(engine, self.initial.id, self.mountpoint, self.spool)
        with self.assertRaises(ValueError):
            bridge.mount(engine, "main", self.store, self.spool)

    @unittest.skipUnless(os.getenv("DRIFT_BIN"), "set DRIFT_BIN to the Blood executable")
    def test_native_read_rename_modify_seal(self):
        engine = bridge.Engine(os.environ["DRIFT_BIN"], self.store)

        def serve(fs, _):
            flag = fs.open("/--help", os.O_RDONLY)
            self.assertEqual(fs.read("/--help", 100, 0, flag), b"literal")
            fs.release(None, flag)
            path = "/hello world.bin"
            fh = fs.open(path, os.O_RDWR)
            pos = bridge.FRAME - 2
            self.assertEqual(fs.read(path, 10, pos, fh), self.content[pos : pos + 10])
            fs.rename(path, "/renamed")
            fs.write(None, b"X\0Y", 1, fh)
            fs.release(None, fh)
            fs.mkdir("/build", 0o755)
            fh = fs.create("/build/out", 0o755)
            fs.write(None, b"result", 0, fh)
            fs.release(None, fh)
            self.assertEqual(self.repo.head("main")[0], self.initial.id)

        output = io.StringIO()
        with patch("reference.driftfs.mount._serve", serve), contextlib.redirect_stdout(output):
            bridge.mount(engine, "main", self.mountpoint, self.spool)
        tip = self.repo.snapshot()
        self.assertEqual(tip.id, output.getvalue().strip())
        self.assertEqual(tip.read("renamed"), self.content[:1] + b"X\0Y" + self.content[4:])
        self.assertEqual(tip.read("build/out"), b"result")
        self.assertEqual(tip.read("keep"), b"same")
        self.assertNotIn("hello world.bin", tip.entries)
        self.assertFalse(self.spool.exists())
        tip.verify()

    @unittest.skipUnless(os.getenv("DRIFT_BIN"), "set DRIFT_BIN to the Blood executable")
    def test_native_conflict_and_rescue(self):
        def serve(fs, _):
            fh = fs.create("/work", 0o644)
            fs.write(None, b"proposal", 0, fh)
            fs.release(None, fh)
            (self.src / "keep").write_bytes(b"winner")
            self.repo.push("main", self.src, self.initial.id)
            fh = fs.open("/keep", os.O_RDONLY)
            self.assertEqual(fs.read("/keep", 100, 0, fh), b"same")
            fs.release(None, fh)

        args = ["--bin", os.environ["DRIFT_BIN"], "--store", str(self.store)]
        with patch("reference.driftfs.mount._serve", serve):
            status = bridge.main(
                [*args, "mount", "main", str(self.mountpoint), "--spool", str(self.spool)]
            )
        self.assertNotEqual(status, 0)
        self.assertTrue((self.spool / "pending.json").is_file())
        self.repo.fork(self.initial.id, "rescue")
        self.assertEqual(bridge.main([*args, "recover", str(self.spool), "rescue"]), 0)
        self.assertEqual(self.repo.snapshot().read("keep"), b"winner")
        self.assertEqual(self.repo.snapshot("rescue").read("work"), b"proposal")
        self.assertEqual(self.repo.snapshot("rescue").read("keep"), b"same")
        self.assertTrue((self.spool / "pending.json").is_file())


if __name__ == "__main__":
    unittest.main()
