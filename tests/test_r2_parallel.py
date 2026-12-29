"""Exercise independent Blood import and checkout windows on one synthetic R2 socket."""

import io
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "mac/Local")]

from bench_r2_upload import PACK, URI, DelayedSDK, fixture, r2_native
from reference.driftfs.repo import Repo
from scripts import astra_folder as folder

BINARY = Path(os.environ.get("DRIFT_BIN", ROOT / "drift")).resolve()
PUTS, GETS = 4, 2


class SharedSDK(DelayedSDK):
    """Hold the first window of both commands until every payload is resident."""

    def __init__(self, root, fault=None):
        super().__init__(root)
        self.fault = fault
        self.barrier = threading.Barrier(PUTS + GETS, action=self.observe, timeout=10)
        self.overlap = None
        self.gets = []
        self.readers = self.peak_reads = self.puts = 0

    def observe(self):
        with self.server.lock:
            connections = len(self.server.connections)
        self.overlap = (self.active, self.readers, connections)

    def upload(self, key, body):
        with self.lock:
            self.puts += 1
            index = self.puts
        if index <= PUTS:
            self.barrier.wait()
        super().upload(key, body)
        if index == 1 and self.fault == "put":
            raise TimeoutError("lost pack acknowledgement")

    def get_object(self, **kwargs):
        reply = super().get_object(**kwargs)
        if "/packs/" not in kwargs["Key"]:
            return reply
        with self.lock:
            self.gets.append((kwargs["Key"], reply["ContentLength"]))
            index = len(self.gets)
            self.readers += 1
            self.peak_reads = max(self.peak_reads, self.readers)
        try:
            if index <= GETS:
                self.barrier.wait()
            if index == 1 and self.fault == "get":
                reply["Body"] = io.BytesIO(bytes(PACK))
            return reply
        finally:
            with self.lock:
                self.readers -= 1


class DesktopSDK(DelayedSDK):
    """Deliver the three PutObject events used by the desktop import guard."""

    def __init__(self, root):
        super().__init__(root)
        self.hooks = {}
        self.meta = SimpleNamespace(events=self)

    def register(self, event, callback):
        self.hooks[event] = callback

    def unregister(self, event, callback):
        if self.hooks.pop(event) is not callback:
            raise AssertionError("unexpected hook")

    def put_object(self, **kwargs):
        context = {}
        self.hooks["before-parameter-build.s3.PutObject"](params=kwargs, context=context)
        self.hooks["before-send.s3.PutObject"]()
        result = super().put_object(**kwargs)
        self.hooks["after-call.s3.PutObject"](
            http_response=SimpleNamespace(status_code=200), context=context
        )
        return result


@unittest.skipUnless(BINARY.is_file(), "requires a native Blood engine")
class ConcurrentTransfer(unittest.TestCase):
    def exercise(self, fault=None):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve(strict=True)
        sdk = SharedSDK(root, fault)
        repo = Repo(sdk.disk)
        seed = root / "seed"
        seed.mkdir()
        for i in range(3):
            (seed / str(i)).write_bytes(bytes([i + 1]) * PACK)
        repo.push("main", seed, base=sdk.base)
        sdk.base, sdk.etag = repo.head("main")
        source = fixture(root, PUTS + 1)
        dest = root / "restored"

        server = r2_native._Server

        def record_server(*args):
            sdk.server = server(*args)
            return sdk.server

        def run(*args):
            return subprocess.run(
                [BINARY, "--store", URI, *args], capture_output=True, timeout=30,
                env=dict(os.environ, DRIFT_CHECKOUT_PREFETCH=str(GETS)),
            )

        with (
            patch.object(r2_native, "_Server", record_server),
            r2_native.transport(sdk.store, pack_puts=PUTS),
            ThreadPoolExecutor(2) as clients,
        ):
            writing = clients.submit(run, "import", source, "asset", "--base", sdk.base)
            reading = clients.submit(run, "checkout", sdk.base, dest)
            upload, restore = writing.result(), reading.result()

        # Each process opens its configured base pool. A checkout adds
        # exactly two GET sockets, independent of the upload width.
        self.assertEqual(sdk.overlap, (PUTS, GETS, 2 * PUTS + GETS))
        self.assertFalse(sdk.server.connections)
        self.assertEqual((sdk.active, sdk.readers, sdk.peak), (0, 0, PUTS))
        self.assertEqual(sdk.peak_reads, GETS)
        if fault == "put":
            self.assertEqual(upload.returncode, 1)
            self.assertEqual({kind for kind, _ in sdk.writes}, {"packs"})
            self.assertEqual(repo.head("main")[0], sdk.base)
        else:
            self.assertEqual(upload.returncode, 0, upload.stderr)
            self.assertEqual(sdk.writes[PUTS + 1 :], [
                ("pages", PUTS + 1), ("commits", PUTS + 1), ("refs", PUTS + 1)
            ])
            tip = upload.stdout.decode().strip()
            self.assertEqual(repo.head("main")[0], tip)
            snapshot = repo.snapshot(tip)
            for path in source.iterdir():
                self.assertTrue(snapshot.read("asset/" + path.name) == path.read_bytes())
        if fault == "get":
            self.assertEqual(restore.returncode, 1)
            self.assertIn(b"corrupt object", restore.stderr)
            self.assertFalse(dest.exists())
        else:
            self.assertEqual(restore.returncode, 0, restore.stderr)
            self.assertEqual(len(sdk.gets), 3)
            self.assertEqual(sum(n for _, n in sdk.gets), 3 * PACK)
            self.assertEqual(set(p.name for p in dest.iterdir()), {"0", "1", "2"})
            for path in seed.iterdir():
                self.assertTrue((dest / path.name).read_bytes() == path.read_bytes())

    def test_pinned_checkout_during_publication(self):
        self.exercise()

    def test_lost_pack_ack_blocks_publication_only(self):
        self.exercise("put")

    def test_corrupt_download_rolls_back_checkout_only(self):
        self.exercise("get")

    def test_desktop_cancel_after_first_accepted_pack_before_publication(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve(strict=True)
            sdk = DesktopSDK(root)
            repo = Repo(sdk.store)
            source = fixture(root, 3)
            plan = dict(action="plan", path="asset", branch="main", source=str(source))
            reviewed = folder.run(repo, plan, native=BINARY)
            request = dict(plan, action="import", base=sdk.base, manifest=reviewed["manifest"])
            stop = threading.Event()

            def progress(event):
                if event["phase"] == "upload" and event["bytes"]:
                    stop.set()

            with r2_native.transport(sdk.store, pack_puts=PUTS):
                with self.assertRaisesRegex(folder.FolderError, "cancelled"):
                    folder.run(repo, request, progress, cancelled=stop.is_set, native=BINARY)
                self.assertTrue(stop.is_set())
                self.assertFalse(sdk.hooks)
                self.assertEqual(sdk.writes, [("packs", 0)])
                self.assertEqual(repo.head("main")[0], sdk.base)
                commit = folder.run(repo, request, native=BINARY)["commit"]
                self.assertFalse(sdk.hooks)
                self.assertEqual(repo.head("main")[0], commit)


if __name__ == "__main__":
    unittest.main(verbosity=2)
