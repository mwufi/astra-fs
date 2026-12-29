"""Interleave two real Mac drive journals on a native loopback gateway over Moto."""

import contextlib
import errno
import importlib.util
import os
import random
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from drive_contention import FileSystem, astra, astra_gateway, service

BINARY = os.environ.get("DRIFT_BIN")
MOTO = importlib.util.find_spec("moto") and importlib.util.find_spec("boto3")
NAME = "take.blend"
PATH = "Shots/" + NAME
BODY = random.Random(28).randbytes((256 << 10) + 37)
STAMP = 1_700_000_000_000_123_456
OFFSET = len(BODY) - 19
EDIT = b"frames"
DRAFT = BODY[:OFFSET] + EDIT + BODY[OFFSET + len(EDIT):]


@unittest.skipUnless(os.getenv("DRIFT_TEST_MOTO") == "1" and BINARY and MOTO, "requires native DRIFT_BIN and optional Moto + boto3")
class CollaborativeEdits(unittest.TestCase):
    def setUp(self):
        import boto3
        import moto
        from botocore.config import Config
        from mac.Local.r2_native import transport
        from reference.driftfs.store import S3Store

        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.home = Path(self.stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        self.stack.enter_context(patch.dict(os.environ, {
            "AWS_CONFIG_FILE": os.devnull, "AWS_SHARED_CREDENTIALS_FILE": os.devnull,
            "AWS_EC2_METADATA_DISABLED": "true",
        }, clear=True))
        self.stack.enter_context(moto.mock_aws())
        client = boto3.client("s3", region_name="us-east-1", config=Config(retries={"total_max_attempts": 1}))
        client.create_bucket(Bucket="test-astra-editors")
        store = S3Store("test-astra-editors", "private", client=client)
        self.stack.enter_context(patch.object(boto3, "client", return_value=client))
        self.stack.enter_context(transport(store))
        options = astra_gateway.options

        def s3(arguments):
            opts = options(arguments)
            opts.store = f"s3://{store.bucket}/{store.prefix}"
            return opts

        self.stack.enter_context(patch.object(astra_gateway, "options", s3))
        self.url = self.stack.enter_context(service(self.home, ["a", "b"], BINARY))
        self.a = self.connect("a")
        self.folder = self.a.create(1, "Shots", 0o755, directory=True)
        self.ino = self.put(BODY)
        self.b = self.connect("b")
        self.old = self.b.lookup(self.b.lookup(1, "Shots"), NAME)
        self.assertEqual(self.b.pin, self.a.pin)

    def connect(self, name, ref="main"):
        role = name if name in ("a", "b") else "agent"
        api = astra.Gateway(self.url, self.home / f"keys/{role}.token")
        self.stack.callback(api.close)
        fs = FileSystem(api, ref, self.home / name, delay=0)
        self.stack.callback(fs.close)
        return fs

    def put(self, data):
        ino = self.a.create(self.folder, NAME, 0o640, exclusive=True)
        self.assertEqual(self.a.write(ino, 0, data), len(data))
        self.a.setattr(ino, mtime=STAMP)
        self.a.fsync(ino)
        self.assertTrue(self.a.synchronize())
        return ino

    def draft(self):
        self.assertEqual(self.b.write(self.old, OFFSET, EDIT), len(EDIT))
        self.b.fsync(self.old)
        self.assertEqual(self.b.status()["pending"], 1)

    def test_recreate_clean(self):
        before = self.b.entries[PATH]
        self.a.remove(self.folder, NAME)
        self.put(BODY)
        self.b.refresh()
        self.assertEqual(self.b.entries[PATH], before)
        self.assertNotEqual(self.b.paths[PATH], self.old)
        with self.assertRaises(OSError) as error:
            self.b.write(self.old, OFFSET, EDIT)
        self.assertEqual(error.exception.errno, errno.ESTALE)

    def test_recreate_dirty(self):
        self.draft()
        self.a.remove(self.folder, NAME)
        self.put(BODY)
        self.b.refresh()
        self.check_conflict()

    def check_conflict(self):
        self.assertTrue(self.b.synchronize())
        observer = self.connect("observer")
        self.assertTrue(observer.read(observer.paths[PATH], 0, len(BODY)) == BODY)
        copies = [p for p in observer.paths if p.startswith("Shots/take (conflict ") and p.endswith(".blend")]
        self.assertEqual(len(copies), 1)
        self.assertTrue(observer.read(observer.paths[copies[0]], 0, len(BODY)) == DRAFT)
        self.assertEqual(self.b.status()["conflicts"], 1)
        self.assertEqual(self.b.status()["pending"], 0)
        self.assertFalse(self.b.synchronize())

    def test_restart_after_recreate(self):
        self.draft()
        self.b.close()
        self.a.remove(self.folder, NAME)
        self.put(BODY)
        self.b = self.connect("b")
        self.check_conflict()

    def test_unrelated_edits_and_remote_chmod(self):
        self.draft()
        self.a.create(self.folder, "other", 0o755, directory=True)
        self.a.setattr(self.ino, mode=0o600)
        self.b.refresh()
        self.assertEqual(self.b.paths[PATH], self.old)
        self.assertTrue(self.b.synchronize())
        observer = self.connect("observer")
        self.assertEqual(observer.entries[PATH]["mode"], 0o600)
        self.assertTrue(observer.read(observer.paths[PATH], 0, len(BODY)) == DRAFT)
        self.assertEqual(self.b.status()["conflicts"], 0)

    def test_changed_and_reverted_while_offline(self):
        self.draft()
        for data in (b"older!", BODY[OFFSET:OFFSET+6]):
            self.a.write(self.ino, OFFSET, data)
            self.a.fsync(self.ino)
            self.assertTrue(self.a.synchronize())
        self.b.refresh()
        self.check_conflict()

    def test_adjacent_refresh_has_no_history_request(self):
        self.a.create(self.folder, "second", 0o755, directory=True)
        with patch.object(self.b.remote, "json", wraps=self.b.remote.json) as requests:
            self.b.refresh()
        self.assertEqual([call.args[0].split("?")[0] for call in requests.call_args_list], ["head", "tree"])
        self.assertEqual(self.b.paths[PATH], self.old)

    def test_lost_history_page_does_not_advance_the_draft(self):
        self.draft()
        base = self.b.pin
        self.a.remove(self.folder, NAME)
        self.put(BODY)
        request = self.b.remote.json

        def offline(route, *args, **kwargs):
            if route.startswith("log?"):
                raise astra.Interrupted("offline")
            return request(route, *args, **kwargs)

        with patch.object(self.b.remote, "json", offline), self.assertRaises(astra.Interrupted):
            self.b.synchronize()
        self.assertEqual(self.b.pin, base)
        self.assertEqual(self.b.status()["pending"], 1)
        self.assertTrue(self.b.read(self.old, 0, len(BODY)) == DRAFT)
        self.b.refresh()
        self.check_conflict()

    def test_recovery_after_local_rename(self):
        self.draft()
        parent = self.b.paths["Shots"]
        self.b.rename(parent, NAME, parent, "next.blend")
        self.b.close()
        self.b = self.connect("b")
        self.assertEqual(self.b.status()["conflicts"], 0)
        self.assertTrue(self.b.synchronize())
        self.a.refresh()
        self.assertTrue(self.a.read(self.a.paths["Shots/next.blend"], 0, len(BODY)) == DRAFT)

    def test_deleted_parent_and_recreated_subtree(self):
        old_folder = self.b.paths["Shots"]
        self.a.remove(self.folder, NAME)
        self.a.remove(1, "Shots", directory=True)
        self.folder = self.a.create(1, "Shots", 0o755, directory=True)
        self.put(BODY)
        self.b.refresh()
        with self.assertRaises(OSError) as failure:
            self.b.create(old_folder, "unintended", 0o644)
        self.assertEqual(failure.exception.errno, errno.ESTALE)
        self.assertNotEqual(self.b.paths[PATH], self.old)


if __name__ == "__main__":
    unittest.main(verbosity=2)
