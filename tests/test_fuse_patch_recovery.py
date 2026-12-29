"""Run DRIFT_TEST_FUSE=1 python3 -IB tests/test_fuse_patch_recovery.py on Linux.

Optionally set DRIFT_BIN to a trusted local drift executable. Each stage
exits a real mount without cleanup, then mounts its journal again.
"""

import contextlib
import json
import os
import select
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_patch_barriers import BASE, CHANGED, astra, connect, live, service
from bridges.cloud.http import Handler

CLIENT = [sys.executable, "-IB", __file__]
BURSTS = {"lost", "churn"}


def mount(point, state, stage):
    class Interrupt(live.FileSystem):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            reclaim = self.journal.reclaim

            def checkpoint():
                if stage == "settled":
                    os._exit(42)
                reclaim()
                if stage == "checkpoint":
                    os._exit(42)

            self.journal.reclaim = checkpoint

        def _record(self, attempt, *, verified_patch=False):
            if stage == "local":
                os._exit(42)
            super()._record(attempt, verified_patch=verified_patch)
            if stage == "intent" or (stage == "receipt" and attempt.commit):
                os._exit(42)

        def _publish(self, frozen, base):
            try:
                return super()._publish(frozen, base)
            except astra.Interrupted:
                if stage in ("lost", "revert"):
                    os._exit(42)
                raise

        def _acknowledge(self, *args):
            super()._acknowledge(*args)
            if stage == "churn":
                os._exit(42)

    if stage != "resume":
        live.FileSystem = Interrupt
    return live.run(SimpleNamespace(branch="main", mountpoint=point, state_dir=state, read_only=False))


def burst(fd=None):
    expected = bytearray(CHANGED)
    for index in range(1024):
        pos = (index * 1777) % (len(expected) - 32)
        body = index.to_bytes(4, "little") * 8
        expected[pos:pos + len(body)] = body
        if fd is not None:
            if os.pwrite(fd, body, pos) != len(body):
                raise OSError("short write")
            if index % 32 == 31:
                os.fsync(fd)
    return bytes(expected)


def write(path, stage):
    with open(path, "r+b", buffering=0) as file:
        fd = file.fileno()
        if os.pwrite(fd, CHANGED[1024:5120], 1024) != 4096:
            raise OSError("short initial write")
        if stage == "receipt" and os.pwrite(fd, b"!", len(BASE)) != 1:
            raise OSError("short extension")  # A resize still records the returned ID.
        os.fsync(fd)
        if stage in BURSTS:
            if not sys.stdin.readline():
                raise OSError("publisher did not reach the reply")
            if burst(fd) != os.pread(fd, len(BASE), 0):
                raise OSError("concurrent edit diverged before crash")


@unittest.skipUnless(os.getenv("DRIFT_TEST_FUSE") == "1", "opt-in Linux FUSE 3 test")
class FuseReplay(unittest.TestCase):
    @contextlib.contextmanager
    def mounted(self, home, url, stage):
        # Keep the mount outside any recursively cleaned directory.
        point = Path(tempfile.mkdtemp(prefix="astra-crash-"))
        env = dict(os.environ, ASTRA_URL=url, ASTRA_TOKEN_FILE=str(home / "keys/writer.token"))
        with subprocess.Popen([*CLIENT, "--mount", point, home / "journal", stage],
                              env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc:
            try:
                self.assertTrue(select.select([proc.stdout], [], [], 30)[0], "FUSE startup timeout")
                line = proc.stdout.readline()
                if not line:
                    self.fail(f"mount failed: {proc.stderr.read()!r}")
                self.assertTrue(live.mounted(point))
                yield point / "file", json.loads(line)
                if stage == "resume":
                    subprocess.run(["fusermount3", "-u", point], check=True, timeout=15)
                self.assertEqual(proc.wait(timeout=30), 0 if stage == "resume" else 42, proc.stderr.read())
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=15)
                if live.mounted(point):
                    subprocess.run(["fusermount3", "-uz", point], check=True, timeout=15)
                self.assertFalse(live.mounted(point))
                point.rmdir()

    def interrupt(self, home, url, stage):
        committed, release = threading.Event(), threading.Event()
        send = Handler._json

        def reply(handler, value, *args, **kwargs):
            if handler.path == "/v1/patch" and "commit" in value:
                committed.set()
                if stage in BURSTS:
                    release.wait(60)
                if stage in ("lost", "revert"):
                    handler.close_connection = True
                    return  # The gateway committed. No headers or body reach the publisher.
            return send(handler, value, *args, **kwargs)

        with patch.object(Handler, "_json", reply), self.mounted(home, url, stage) as (path, _):
            with subprocess.Popen([*CLIENT, "--write", path, stage], stdin=subprocess.PIPE) as writer:
                try:
                    if stage in BURSTS:
                        self.assertTrue(committed.wait(30), "patch never committed")
                    writer.communicate(input=b"go\n", timeout=45)
                    self.assertEqual(writer.returncode, 0)
                finally:
                    release.set()
                    if writer.poll() is None:
                        writer.kill()
        self.assertEqual(committed.is_set(), stage not in ("local", "intent"))

    def test_kernel_restart(self):
        for stage in ("local", "intent", "receipt", "settled", "checkpoint", "lost", "churn", "revert"):
            with self.subTest(stage=stage), tempfile.TemporaryDirectory() as tmp, contextlib.ExitStack() as stack:
                home = Path(tmp).resolve()
                url = stack.enter_context(service(home, ["writer"], os.getenv("DRIFT_BIN")))
                peer = stack.enter_context(contextlib.closing(connect(home, url, "peer")))
                ino = peer.create(1, "file", 0o644)
                peer.write(ino, 0, BASE)
                self.assertTrue(peer.synchronize(force=True))
                self.interrupt(home, url, stage)
                expected = CHANGED + (b"!" if stage == "receipt" else b"")
                if stage in BURSTS:
                    expected = burst()
                if stage == "revert":
                    peer.refresh()
                    ino = peer.lookup(1, "file")
                    peer.write(ino, 0, BASE)
                    self.assertTrue(peer.synchronize(force=True))
                    for stamp in range(65):
                        peer.setattr(ino, mtime=stamp)
                    expected = BASE
                with self.mounted(home, url, "resume") as (path, status):
                    self.assertEqual(status["conflicts"], 0)
                    # The worker starts before the ready message. A queued
                    # generation may already have finished publishing.
                    if stage not in BURSTS and stage not in ("local", "intent"):
                        self.assertEqual(status["pending"], 0)
                    self.assertEqual(subprocess.check_output(["cat", path], timeout=20), expected)
                peer.refresh()
                self.assertEqual(peer.read(peer.lookup(1, "file"), 0, len(BASE) + 8), expected)
                count = 2 if stage in BURSTS or stage == "revert" else 1
                self.assertEqual(peer.api.json("meter")["patches"], count)


if __name__ == "__main__":
    if sys.argv[1:2] == ["--mount"]:
        sys.exit(mount(*sys.argv[2:]))
    if sys.argv[1:2] == ["--write"]:
        sys.exit(write(*sys.argv[2:]))
    unittest.main(verbosity=2)
