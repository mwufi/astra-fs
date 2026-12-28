"""Exercise the real overlay without needing /dev/fuse or a privileged runner.

Set DRIFT_BIN to the native executable to run the cross-language workflows.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from bridges import mount as bridge
from reference.driftfs.repo import Repo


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
        with patch.object(bridge.fuse, "_serve", serve), contextlib.redirect_stdout(output):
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
        with patch.object(bridge.fuse, "_serve", serve):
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
