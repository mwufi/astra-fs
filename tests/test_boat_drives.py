"""Replay the three-drive race over loopback, without mounts, accounts or VMs."""

import contextlib
import hashlib
import importlib.util
import io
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
from bridges.cloud.origin import Error, Origin, Upload
from reference.driftfs.store import Conflict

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
                reply.pop("patch_metadata")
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

    def full_and_sparse_uploads(self):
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
        fs.patch_max = fs.api.json("access")["patch_max"]
        self.assertTrue(fs.patch_metadata)
        # Preserve the same single-parent invariant for a byte overwrite,
        # sparse growth and pure truncate. Never promote these to uploads.
        for mode, stamp, contents in [(0o755, 0, b"tXird"), (0o600, -9, b"tXird\0\0!"), (0, 11, b"tX")]:
            base = fs.pin
            if len(contents) == 5:
                fs.write(ino, 1, b"X")
            elif len(contents) > 5:
                fs.write(ino, 7, b"!")
            else:
                fs.setattr(ino, size=2)
            fs.setattr(ino, mode=mode, mtime=stamp)
            with patch.object(astra, "transfer", side_effect=AssertionError("full upload")):
                self.assertTrue(fs.synchronize())
            peer.refresh()
            self.assertEqual(fs.pin, peer.pin)
            self.assertEqual(peer.api.json(f"log?ref={peer.pin}&limit=1")["commits"][0]["parents"], [base])
            other = peer.lookup(1, "tool")
            self.assertEqual(peer.getattr(other)["mode"], mode)
            self.assertEqual(peer.getattr(other)["mtime"], stamp)
            self.assertEqual(peer.read(other, 0, 99), contents)
            self.assertEqual(fs.status()["pending"], 0)
        meter = fs.api.json("meter")
        self.assertEqual((meter["upload_bytes"], meter["patch_bytes"], meter["patches"]), (17, 2, 3))

    def test_local_new_and_replaced_executable(self):
        self.full_and_sparse_uploads()

    def test_legacy_gateway_only_accepts_implicit_metadata(self):
        self.start()
        fs = self.connect("older", legacy=True)
        self.assertIs(fs.upload_metadata, False)
        public = fs.create(1, "public", 0o644)
        fs.write(public, 0, b"ok")
        self.assertTrue(fs.synchronize())
        base = fs.pin
        private = fs.create(1, "private", 0o600)
        fs.write(private, 0, b"secret")
        for mode, stamp in [(0o600, None), (0o755, None), (0o644, 0)]:
            fs.setattr(private, mode=mode, mtime=stamp)
            with patch.object(astra, "transfer") as transfer, self.assertRaisesRegex(astra.Error, "update"):
                fs.synchronize()
            transfer.assert_not_called()
            self.assertEqual(fs.status()["pending"], 1)
            self.assertEqual(fs.api.head("main"), base)
        fs.close()
        upgraded = self.connect("older")
        self.assertTrue(upgraded.synchronize())
        self.assertEqual(upgraded.getattr(upgraded.lookup(1, "private"))["mtime"], 0)
        self.assertEqual(upgraded.api.json("meter")["upload_bytes"], 8)

    def test_old_gateway_cannot_split_permissions_from_a_sparse_patch(self):
        self.start()
        fs = self.connect("legacy", legacy=True)
        ino = fs.create(1, "tool", 0o644)
        fs.write(ino, 0, b"older")
        self.assertTrue(fs.synchronize())
        fs.write(ino, 0, b"b")
        self.assertTrue(fs.synchronize())  # Ordinary PATCH/1 remains usable.
        base = fs.pin
        fs.write(ino, 0, b"X")
        fs.setattr(ino, mode=0o600, mtime=-1)
        with (
            patch.object(astra, "transfer", side_effect=AssertionError("expanded patch")),
            self.assertRaisesRegex(astra.Error, "update the gateway"),
        ):
            fs.synchronize()
        self.assertEqual(fs.status()["pending"], 1)
        self.assertEqual(fs.api.head("main"), base)
        self.assertEqual(fs.api.json("meter")["patch_bytes"], 1)
        fs.close()
        fs = self.connect("legacy")
        self.assertTrue(fs.synchronize())
        self.assertEqual(fs.api.json(f"log?ref={fs.pin}&limit=1")["commits"][0]["parents"], [base])
        self.assertEqual(fs.api.json("meter")["patch_bytes"], 2)
        self.assertEqual(fs.entries["tool"]["mode"], 0o600)
        self.assertEqual(fs.entries["tool"]["mtime"], -1)

    def test_metadata_part_of_upload_identity_and_strict_wire_shape(self):
        self.start()
        api = self.mac.api
        fields = dict(branch="main", base=self.mac.pin, path="tool", size=0,
                      sha256=hashlib.sha256(b"").hexdigest(), message="check")
        requests = [fields, dict(fields, mode=0), dict(fields, mode=0, mtime=0),
                    dict(fields, mode=0o755, mtime=0)]
        states = [api.json("uploads", req) for req in requests]
        self.assertEqual(len({state["id"] for state in states}), len(states))
        for req, state in zip(requests, states):
            self.assertEqual(api.json("uploads", req), state)
            self.assertEqual(astra.position(state, 0, metadata=req), state)
        for extra in (
            {"mtime": 0}, {"mode": -1}, {"mode": 0o1000}, {"mode": False}, {"mode": None},
            {"mode": 0, "mtime": True}, {"mode": 0, "mtime": None}, {"mode": 0, "mtime": 1 << 63},
            {"mode": 0, "mtime": -(1 << 63) - 1}, {"mode": 0, "unknown": 4},
        ):
            with self.subTest(extra=extra), self.assertRaises(Error):
                Upload.parse(fields | extra)
        for changed in ({"mode": False}, {"mode": 0o644}, {"mtime": False}, {"mtime": -1},
                        {"path": "other"}, {"commit": fields["base"]}):
            with self.subTest(changed=changed), self.assertRaisesRegex(astra.Error, "metadata"):
                astra.position(states[2] | changed, 0, metadata=requests[2])

    def test_missing_echo_stops_before_upload_and_mismatch_keeps_journal_on_replay(self):
        self.start()
        fs = self.mac
        ino = fs.create(1, "tool", 0o755)
        fs.write(ino, 0, b"private")
        fs.setattr(ino, mtime=0)
        send = fs.remote.json

        def stripped(route, *args, **kwargs):
            reply = send(route, *args, **kwargs)
            if route == "uploads":
                reply.pop("mode")
            return reply

        with patch.object(fs.remote, "json", stripped), self.assertRaisesRegex(astra.Error, "metadata"):
            fs.synchronize()
        self.assertEqual(fs.status()["pending"], 1)
        self.assertEqual(fs.api.json("meter")["upload_bytes"], 0)
        self.assertEqual(fs.api.head("main"), fs.pin)
        tree = fs.remote.tree

        def wrong(pin):
            reply = tree(pin)
            reply["entries"][0]["mode"] = 0o644
            return reply

        with patch.object(fs.remote, "tree", wrong):
            for _ in range(2):  # Both the immediate ACK and recovery must fail closed.
                with self.assertRaisesRegex(astra.Error, "metadata"):
                    fs.synchronize()
                self.assertEqual(fs.status()["pending"], 1)
                attempt, = fs.journal.attempts()
                self.assertTrue(attempt.atomic_metadata)
        fs.close()
        resumed = self.connect("mac")
        self.assertEqual(resumed.status()["pending"], 0)
        self.assertEqual(resumed.getattr(resumed.lookup(1, "tool"))["mode"], 0o755)
        self.assertFalse(resumed.synchronize())
        self.assertEqual(resumed.api.json("meter")["upload_bytes"], 7)

    def test_lost_server_receipt_requires_exact_metadata_even_with_matching_bytes(self):
        self.start()
        api = self.mac.api
        data = b"#!/bin/sh\n"
        staged = self.home / "staged"
        staged.write_bytes(data)
        request = dict(branch="main", base=self.mac.pin, path="tool", size=len(data),
                       sha256=hashlib.sha256(data).hexdigest(), message="check", mode=0o755, mtime=0)
        key = api.json("uploads", request)["id"]
        commit = astra.transfer(api, io.BytesIO(data), request, lambda: None)
        with contextlib.closing(Origin(self.home / "objects")) as origin:
            self.assertEqual(origin.recover(Upload.parse(request), key, staged), commit)
            for change in ({"mode": 0o644}, {"mtime": -1}):
                with self.subTest(change=change), self.assertRaises(Conflict):
                    origin.recover(Upload.parse(request | change), key, staged)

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
        self.full_and_sparse_uploads()
        self.assertTrue(client.head_object(Bucket=store.bucket, Key="private/refs/main")["ContentLength"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
