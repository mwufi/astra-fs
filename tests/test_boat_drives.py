"""Replay the three-drive race over loopback, without mounts, accounts or VMs."""

import contextlib
import hashlib
import importlib.util
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))
from drive_contention import FileSystem, astra, astra_gateway, service
from boat_drives import check_desktop
from bridges.cloud.origin import Error, Upload

MOTO = importlib.util.find_spec("moto") and importlib.util.find_spec("boto3")


class Publication(unittest.TestCase):
    def setUp(self):
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.home = Path(self.stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        self.binary = os.environ.get("DRIFT_BIN")

    def start(self):
        self.url = self.stack.enter_context(service(self.home, ["a", "b"], self.binary))
        self.mac = self.connect("mac")
        self.assertIs(self.mac.upload_metadata, True)

    def connect(self, name, role="agent", *, legacy=False):
        api = astra.Gateway(self.url, self.home / f"keys/{role}.token")
        self.stack.callback(api.close)
        send = api.json

        def answer(route, *args, **kwargs):
            reply = send(route, *args, **kwargs)
            if route == "access" and legacy:
                reply.pop("upload_metadata")
            return reply

        with patch.object(api, "json", answer):
            fs = FileSystem(api, "main", self.home / name, delay=0)
        self.stack.callback(fs.close)
        return fs

    def test_two_peers_advance_before_mac_receives_ack(self):
        self.start()
        first, second = self.connect("first", "a"), self.connect("second", "b")
        folder = first.create(1, "Shared", 0o755, directory=True)
        request = first.create(folder, "request.txt", 0o644)
        first.write(request, 0, b"agent A\n")
        self.assertTrue(first.synchronize())
        fs = self.mac
        fs.refresh()
        parent = fs.lookup(1, "Shared")
        temp = fs.create(parent, ".review", 0o600, exclusive=True)
        fs.write(temp, 0, b"accepted\n")
        fs.fsync(temp)
        fs.rename(parent, ".review", parent, "answer.txt")
        base = fs.pin
        before = fs.api.json("meter")["upload_bytes"]
        transfer = astra.transfer

        def peers(*args):
            pin = transfer(*args)
            first.refresh()
            self.assertEqual(first.pin, pin)
            self.assertEqual(first.api.json(f"log?ref={pin}&limit=1")["commits"][0]["parents"], [base])
            answer = first.lookup(folder, "answer.txt")
            self.assertEqual(first.getattr(answer)["mode"], 0o600)
            self.assertEqual(first.read(answer, 0, 9), b"accepted\n")
            first.rename(folder, "request.txt", folder, "done.txt")
            second.refresh()
            other = second.lookup(1, "Shared")
            second.remove(other, "answer.txt")
            return pin

        with patch.object(astra, "transfer", peers):
            self.assertTrue(fs.synchronize())
        self.assertFalse(fs.synchronize())
        status = fs.status()
        check_desktop(self.home, status, self.url, fs.api.token)
        self.assertEqual(status["publications"], 1)
        self.assertEqual(status["commit"], second.pin)
        self.assertEqual([name for name, _ in fs.readdir(parent)], ["done.txt"])
        self.assertEqual(fs.api.json("meter")["upload_bytes"] - before, 9)
        # A failed lab run must retain the invariant, counters and history.
        with self.assertRaisesRegex(RuntimeError, "pending=0, conflicts=1"):
            check_desktop(self.home, dict(status, conflicts=1), self.url, fs.api.token)
        diagnostics = (self.home / "drive-mac.json").read_text()
        self.assertNotIn(fs.api.token, diagnostics)
        report = json.loads(diagnostics)
        self.assertEqual([item["answer_mode"] for item in report["history"][:4]], [None, 0o600, 0o600, None])

    def full_uploads(self):
        self.start()
        fs = self.mac
        fs.patch_max = 0
        ino = fs.create(1, "tool", 0o755)
        peer = self.connect("peer", "a")
        for mode, stamp, contents in [(0o755, 0, b"first"), (0, -92, b"other"), (0o700, 18, b"third")]:
            base = fs.pin
            fs.write(ino, 0, contents)
            fs.setattr(ino, mode=mode, mtime=stamp)
            self.assertTrue(fs.synchronize())
            peer.refresh()
            self.assertEqual(fs.pin, peer.pin)
            history = peer.api.json(f"log?ref={peer.pin}&limit=1")["commits"]
            self.assertEqual(history[0]["parents"], [base])
            other = peer.lookup(1, "tool")
            self.assertEqual(peer.getattr(other)["mode"], mode)
            self.assertEqual(peer.getattr(other)["mtime"], stamp)
            self.assertEqual(peer.read(other, 0, 99), contents)
            self.assertEqual(fs.status()["pending"], 0)
        self.assertEqual(fs.api.json("meter")["upload_bytes"], 15)

    def test_local_new_and_replaced_executable(self):
        self.full_uploads()

    @unittest.skipUnless(MOTO, "optional in-process Moto and boto3")
    def test_s3_new_and_replaced_executable(self):
        import boto3
        import moto
        from botocore.config import Config
        from mac.Local.r2_native import transport
        from reference.driftfs.store import S3Store

        self.stack.enter_context(patch.dict(os.environ, {
            "AWS_CONFIG_FILE": os.devnull, "AWS_SHARED_CREDENTIALS_FILE": os.devnull,
            "AWS_EC2_METADATA_DISABLED": "true",
        }, clear=True))
        self.stack.enter_context(moto.mock_aws())
        client = boto3.client("s3", region_name="us-east-1", config=Config(retries={"total_max_attempts": 1}))
        client.create_bucket(Bucket="test-astra-atomic")
        store = S3Store("test-astra-atomic", "private", client=client)
        self.stack.enter_context(patch.object(boto3, "client", return_value=client))
        if self.binary:
            self.stack.enter_context(transport(store))
        options = astra_gateway.options

        def s3(arguments):
            opts = options(arguments)
            opts.store = f"s3://{store.bucket}/{store.prefix}"
            return opts

        self.stack.enter_context(patch.object(astra_gateway, "options", s3))
        self.full_uploads()
        self.assertTrue(client.head_object(Bucket=store.bucket, Key="private/refs/main")["ContentLength"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
