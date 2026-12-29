"""Crash a live writer around the durable patch intent, reply and settlement."""

import contextlib
import errno
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "scripts"), str(ROOT / "tests")]
import astra_mount as live
from drive_contention import astra, service

BASE = b"a" * 8192
CHANGED = BASE[:1024] + b"x" * 4096 + BASE[5120:]
LATER = CHANGED[:1026] + b"next" + CHANGED[1030:8190] + b"tail"


def connect(home, url, name):
    token = (home / "keys/writer.token").read_text().strip()
    return live.FileSystem(astra.Gateway.session(url, token), "main", home / name)


def crash(home, url, stage):
    fs = connect(home, url, "writer")
    ops = live.Operations(fs)
    fd = ops.open("/file", os.O_RDWR | os.O_SYNC)
    ops.write(None, b"x" * 4096, 1024, fd)
    ops.fsync(None, 0, fd)
    record, settle, ack = fs._record, fs._settle, fs._acknowledge

    def save(attempt, **kwargs):
        if stage == "lost" and attempt.commit:
            os._exit(42)
        record(attempt, **kwargs)
        if stage == "intent" and not attempt.commit:
            os._exit(42)
        if attempt.commit and stage == "reply":
            os._exit(42)
        if attempt.commit and stage == "later":
            ops.write(None, b"next", 1026, fd)
            ops.write(None, b"tail", 8190, fd)
            ops.fsync(None, 0, fd)
            os._exit(42)

    def retire(*args):
        settle(*args)
        if stage == "retire" and fs.journal.db.in_transaction:
            os._exit(42)

    def done(*args):
        ack(*args)
        if stage == "done":
            os._exit(42)

    fs._record, fs._settle, fs._acknowledge = save, retire, done
    fs.synchronize(force=True)
    raise AssertionError("crash point not reached")


class PatchBarriers(unittest.TestCase):
    def setUp(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        self.home = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        self.url = stack.enter_context(service(self.home, ["writer"], os.getenv("DRIFT_BIN")))
        self.peer = stack.enter_context(contextlib.closing(connect(self.home, self.url, "peer")))
        self.ino = self.peer.create(1, "file", 0o644)
        self.peer.write(self.ino, 0, BASE)
        self.assertTrue(self.peer.synchronize(force=True))

    def interrupt(self, stage):
        child = subprocess.run([sys.executable, "-IB", __file__, "--crash", self.home, self.url, stage],
                               timeout=30)
        self.assertEqual(child.returncode, 42)
        path = self.home / "writer/writes.sqlite"
        with contextlib.closing(sqlite3.connect(path)) as db:
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone(), ("ok",))
            attempts = [json.loads(row[0]) for row in db.execute("SELECT evidence FROM attempts")]
            if stage == "done":
                self.assertEqual(attempts, [])
                self.assertIsNone(db.execute("SELECT 1 FROM edits").fetchone())
            else:
                self.assertEqual(len(attempts), 1)
                self.assertIsNone(attempts[0]["commit"])
                self.assertTrue(attempts[0]["checks"])
                self.assertEqual(attempts[0]["base"], self.peer.pin)
                return attempts[0]["message"]

    def test_exit_before_send_retries_once(self):
        self.interrupt("intent")
        with contextlib.closing(connect(self.home, self.url, "writer")) as fs:
            self.assertEqual(fs.status()["pending"], 1)
            self.assertTrue(fs.synchronize(force=True))
            self.assertFalse(fs.synchronize(force=True))
        self.peer.refresh()
        self.assertEqual(self.peer.read(self.peer.lookup(1, "file"), 0, len(BASE)), CHANGED)
        self.assertEqual(self.peer.api.json("meter")["patches"], 1)

    def test_lost_reply_and_exit_before_during_and_after_settlement(self):
        for stage in ("lost", "reply", "retire", "done"):
            with self.subTest(stage=stage):
                self.peer.write(self.peer.lookup(1, "file"), 0, BASE)
                self.peer.synchronize(force=True)
                before = self.peer.api.json("meter")["patches"]
                marker = self.interrupt(stage)
                self.peer.refresh()
                # A peer can copy the marker once it becomes public. Only
                # the original direct child may supply the accepted pin.
                self.peer.api.json("apply", {
                    "branch": "main", "base": self.peer.pin, "message": marker or "After settlement",
                    "ops": [{"op": "mkdir", "path": stage, "mode": 0o755}],
                })
                self.peer.refresh()
                with contextlib.closing(connect(self.home, self.url, "writer")) as fs:
                    self.assertEqual(fs.status()["pending"], 0)
                    self.assertEqual(fs.status()["conflicts"], 0)
                    self.assertFalse(fs.synchronize(force=True))
                    self.assertEqual(fs.read(fs.lookup(1, "file"), 0, len(BASE)), CHANGED)
                    self.assertEqual(fs.pin, self.peer.pin)
                self.assertEqual(self.peer.api.json("meter")["patches"], before + 1)

    def test_ack_cannot_retire_new_writes_or_overwrite_a_later_peer(self):
        self.interrupt("later")
        self.peer.refresh()
        other = b"peer" + CHANGED[4:]
        with self.assertRaises(OSError) as stale:
            self.peer.write(self.ino, 0, b"peer")
        self.assertEqual(stale.exception.errno, errno.ESTALE)
        self.peer.write(self.peer.lookup(1, "file"), 0, b"peer")
        self.assertTrue(self.peer.synchronize(force=True))
        with contextlib.closing(connect(self.home, self.url, "writer")) as fs:
            self.assertEqual(fs.status()["pending"], 1)
            self.assertEqual(fs.status()["conflicts"], 1)
            self.assertEqual(fs.read(fs.lookup(1, "file"), 0, len(BASE)), other)
            self.assertTrue(fs.synchronize(force=True))
        self.peer.refresh()
        self.assertEqual({self.peer.read(ino, 0, 9000) for _, ino in self.peer.readdir(1)}, {LATER, other})

    def test_lost_reply_before_a_peer_revert_and_long_history(self):
        original = self.peer.entries["file"]["content_id"]
        self.interrupt("lost")
        self.peer.refresh()
        ino = self.peer.lookup(1, "file")
        self.assertEqual(self.peer.read(ino, 0, len(BASE)), CHANGED)
        self.peer.write(ino, 0, BASE)
        self.assertTrue(self.peer.synchronize(force=True))
        self.assertEqual(self.peer.entries["file"]["content_id"], original)
        # Put the acknowledged save beyond a single history response.
        for i in range(65):
            self.peer.setattr(ino, mtime=i)
        tip = self.peer.pin
        with contextlib.closing(connect(self.home, self.url, "writer")) as fs:
            self.assertFalse(fs.synchronize(force=True), "replayed a save over a peer's revert")
            self.assertEqual(fs.status()["pending"], 0)
            self.assertEqual(fs.pin, tip)
            self.assertEqual(fs.read(fs.lookup(1, "file"), 0, len(BASE)), BASE)

    def test_incomplete_or_cyclic_history_does_not_discard_the_intent(self):
        self.interrupt("reply")
        self.peer.refresh()
        tip = self.peer.pin
        send = astra.Gateway.json
        for page in ([], [{"id": tip, "parents": []}], [{"id": tip, "parents": [tip]}]):
            def broken(api, route, *args, **kwargs):
                if route.startswith("log?"):
                    return {"commits": page}
                return send(api, route, *args, **kwargs)

            with (patch.object(astra.Gateway, "json", broken),
                  patch.object(astra.Gateway, "session", return_value=self.peer.api),
                  self.assertRaises(astra.Error)):
                live.FileSystem(self.peer.api, "main", self.home / "writer")
            with contextlib.closing(sqlite3.connect(self.home / "writer/writes.sqlite")) as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM attempts").fetchone(), (1,))
        with contextlib.closing(connect(self.home, self.url, "writer")) as fs:
            self.assertFalse(fs.synchronize(force=True))
            self.assertEqual(fs.status()["pending"], 0)

    def test_exact_evidence_required_and_metadata_or_resize_keeps_receipt(self):
        for kind in ("plain", "missing", "mode", "time", "truncate", "upload"):
            with self.subTest(kind=kind):
                fs = self.peer
                if kind == "upload":
                    ino = fs.create(1, "new", 0o644)
                else:
                    ino = self.ino
                fs.write(ino, 123, kind.encode())
                if kind == "mode":
                    fs.setattr(ino, mode=0o600)
                if kind == "time":
                    fs.setattr(ino, mtime=42)
                if kind == "truncate":
                    fs.setattr(ino, size=4096)
                send = fs._record
                phases = []

                def capture(attempt, **kwargs):
                    if kind == "missing" and attempt.commit:
                        with fs.journal.db:
                            fs.journal.clear_attempt(attempt.edit.key)
                    before = fs.journal.db.total_changes
                    send(attempt, **kwargs)
                    if kind == "plain" and attempt.commit:
                        self.assertEqual(fs.journal.db.total_changes, before)
                    saved, = fs.journal.attempts()
                    phases.append(saved.commit)
                    self.assertFalse(fs.journal.db.in_transaction)

                with patch.object(fs, "_record", capture):
                    self.assertTrue(fs.synchronize(force=True))
                self.assertEqual(len(phases), 2)
                self.assertIsNone(phases[0])
                self.assertEqual(phases[1] is None, kind == "plain")
                self.assertEqual(list(fs.journal.attempts()), [])


if __name__ == "__main__":
    if sys.argv[1:2] == ["--crash"]:
        crash(Path(sys.argv[2]), sys.argv[3], sys.argv[4])
    unittest.main(verbosity=2)
