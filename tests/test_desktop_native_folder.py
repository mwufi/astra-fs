"""Run the desktop folder boundary against an actual Blood binary and disposable stores."""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "mac/Local")]

import r2_native

from reference.driftfs.repo import Repo
from reference.driftfs.store import LocalStore, S3Store
from scripts import astra_folder as folder

BIN = Path(os.getenv("DRIFT_BIN", ROOT / "drift")).resolve()
MOTO = importlib.util.find_spec("moto") and importlib.util.find_spec("boto3")
DEST = "-Workspace/🪁/node_modules"


@unittest.skipUnless(BIN.is_file(), "set DRIFT_BIN to a native build")
class DesktopNative(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.store = self.root / "objects"
        self.source = self.root / "node_modules"
        self.seed = self.root / "seed"
        self.seed.mkdir()
        (self.seed / "keep").write_bytes(b"before")
        (self.seed / "Straße").mkdir()
        (self.source / ".bin").mkdir(parents=True)
        (self.source / "empty").mkdir()
        (self.source / "foo").mkdir()
        self.tool = self.source / "foo/bin.js"
        self.tool.write_bytes(b"command")
        self.tool.chmod(0o751)
        (self.source / ".bin/foo").symlink_to("../foo/bin.js")
        self.repo = Repo(self.store, self.root / "cache")
        self.base = self.repo.push("main", self.seed).id
        self.plan = dict(action="plan", path=DEST, branch="main", source=str(self.source))

    def request(self):
        plan = folder.run(self.repo, self.plan, native=BIN)
        return dict(self.plan, action="import", base=plan["base"], manifest=plan["manifest"])

    def verify(self, commit):
        return dict(action="verify", path=DEST, revision=commit, source=str(self.source))

    def roundtrip(self):
        events = []
        request = self.request()
        with (
            patch.object(folder, "chunks", side_effect=AssertionError("Python content read")),
            patch.object(folder, "_pack_data", side_effect=AssertionError("Python pack read")),
            patch.object(folder.astra, "regular", side_effect=AssertionError("Python file open")),
        ):
            saved = folder.run(self.repo, request, events.append, native=BIN)
            checked = folder.run(self.repo, self.verify(saved["commit"]), events.append, native=BIN)
        self.assertEqual(checked, dict(saved, action="verify"))
        self.assertEqual(checked["manifest"], request["manifest"])
        self.assertEqual((checked["files"], checked["directories"], checked["links"]), (1, 4, 1))
        self.assertEqual(events[-1], dict(phase="verify", files=1, bytes=7))
        self.assertIn(dict(phase="upload", files=1, bytes=7), events)
        snapshot = self.repo.snapshot()
        self.assertEqual(snapshot.id, saved["commit"])
        self.assertEqual(snapshot.commit["parents"], [request["base"]])
        self.assertEqual(snapshot.read("keep"), b"before")
        self.assertEqual(snapshot.entry(DEST + "/foo/bin.js")["mode"], 0o751)
        with self.assertRaisesRegex(folder.FolderError, "branch changed"):
            folder.run(self.repo, request, native=BIN)
        return saved["commit"]

    def test_cold_native_copy_verify_and_exclusive_reference_restore(self):
        tip = self.roundtrip()
        dest = self.root / "restore"
        restore = dict(action="restore", path=DEST, revision=tip, destination=str(dest))
        folder.run(self.repo, restore, native=self.root / "absent")
        self.assertEqual((dest / ".bin/foo").readlink(), Path("../foo/bin.js"))
        with self.assertRaises(folder.FolderError):
            folder.run(self.repo, restore, native=BIN)
        loc = self.repo.snapshot().entry(DEST + "/foo/bin.js")["chunks"][0]
        self.repo.blob("packs", loc[2])
        pack = self.store / "packs" / loc[2][:2] / loc[2]
        pack.write_bytes(b"x" * pack.stat().st_size)
        with self.assertRaisesRegex(folder.FolderError, "Integrity"):
            folder.run(self.repo, self.verify(tip), native=BIN)

    def test_policy_is_checked_before_starting_native(self):
        request = self.request()
        with patch.object(folder, "_native_command", side_effect=AssertionError("started")):
            with self.assertRaisesRegex(folder.FolderError, "private settings"):
                folder.run(self.repo, request, private_roots=[self.source / "foo"], native=BIN)
            with self.assertRaisesRegex(folder.FolderError, "never overwrites"):
                folder.run(self.repo, dict(request, path="KEEP/file"), native=BIN)
            with self.assertRaisesRegex(folder.FolderError, "never overwrites"):
                folder.run(self.repo, dict(request, path="STRASSE/file"), native=BIN)
            with self.assertRaisesRegex(folder.FolderError, "reserved"):
                folder.run(self.repo, dict(request, path=".ASTRA.json/item"), native=BIN)
            # Some Mac volumes alias the second spelling at creation time.
            (self.source / "ß").touch()
            if not (self.source / "ss").exists():
                (self.source / "ss").touch()
                with self.assertRaisesRegex(folder.FolderError, "collide"):
                    folder.run(self.repo, request, native=BIN)

    def test_cancel_at_staged_commit_and_late_file_change_both_prevent_publication(self):
        request = self.request()
        for cancel in (True, False):
            stopped = threading.Event()

            def progress(event):
                if event["phase"] == "upload" and event["files"]:
                    if cancel:
                        stopped.set()
                    else:
                        self.tool.write_bytes(b"changed")

            with self.assertRaisesRegex(folder.FolderError, "cancelled" if cancel else "changed"):
                folder.run(self.repo, request, progress, cancelled=stopped.is_set, native=BIN)
            self.assertEqual(self.repo.head("main")[0], self.base)

    def test_native_failure_is_private_and_never_falls_back(self):
        request = self.request()
        self.tool.write_bytes(b"changed")
        before = set(self.store.rglob("*"))
        with self.assertRaisesRegex(folder.FolderError, "source changed"):
            folder.run(self.repo, request, native=BIN)
        self.assertEqual(set(self.store.rglob("*")), before)
        self.tool.write_bytes(b"command")
        with self.assertRaises(folder.FolderError) as caught:
            folder.run(self.repo, request, native=self.root / "private-diagnostic")
        self.assertNotIn("private-diagnostic", str(caught.exception))
        self.assertEqual(self.repo.head("main")[0], self.base)

    def test_mismatched_helper_cannot_publish_a_different_child_of_the_same_base(self):
        request = self.request()
        self.repo.fork(self.base, "other")
        self.tool.write_bytes(b"changed")
        changed = folder.run(self.repo, dict(self.request(), branch="other"))["commit"]
        self.tool.write_bytes(b"command")
        self.repo.fork(self.base, "replaced")
        replacement = self.root / "replacement"
        shutil.copytree(self.source, replacement / DEST, symlinks=True)
        # Even a matching subtree must not remove existing workspace entries.
        replaced = self.repo.push("replaced", replacement, base=self.base).id
        for candidate in (changed, replaced):
            self.assertEqual(self.repo.snapshot(candidate).commit["parents"], [self.base])
            with (
                patch.object(folder, "_native_command", return_value=(candidate + "\n").encode()),
                self.assertRaises(folder.FolderError),
            ):
                folder.run(self.repo, request, native=BIN)
            self.assertEqual(self.repo.head("main")[0], self.base)

    def test_cancel_while_waiting_for_local_publication_lock(self):
        request = self.request()
        stopped = threading.Event()
        original = LocalStore.read_ref

        def after_lock(store, key):
            ref = original(store, key)
            if store is not self.repo.io.store:
                stopped.set()
            return ref

        with (
            patch.object(LocalStore, "read_ref", after_lock),
            self.assertRaisesRegex(folder.FolderError, "cancelled"),
        ):
            folder.run(self.repo, request, cancelled=stopped.is_set, native=BIN)
        self.assertTrue(stopped.is_set())
        self.assertEqual(self.repo.head("main")[0], self.base)

    def test_cancel_after_first_pack_stops_large_copy_without_staging_a_commit(self):
        size = 4 << 20
        for i in range(3):
            (self.source / str(i)).write_bytes(bytes([65 + i]) * size)
        request = self.request()
        before = set(self.store.glob("packs/*/*"))
        commits = set(self.store.glob("commits/*/*"))
        stopped = threading.Event()
        events = []

        def stop_after_pack(event):
            events.append(event)
            if event["phase"] == "upload" and event["bytes"]:
                stopped.set()

        with self.assertRaisesRegex(folder.FolderError, "cancelled"):
            folder.run(self.repo, request, stop_after_pack, cancelled=stopped.is_set, native=BIN)
        self.assertEqual(events[-1], dict(phase="upload", files=0, bytes=size))
        added = set(self.store.glob("packs/*/*")) - before
        self.assertEqual([item.stat().st_size for item in added], [size])
        self.assertEqual(set(self.store.glob("commits/*/*")), commits)
        self.assertEqual(self.repo.head("main")[0], self.base)

        events.clear()
        result = folder.run(self.repo, request, events.append, native=BIN)
        counts = [event["bytes"] for event in events]
        self.assertEqual(counts, sorted(counts))
        self.assertEqual(counts[-1], result["bytes"])
        self.assertEqual(events[-1]["files"], result["files"])

    def test_packaged_script_chooses_only_the_bundled_binary(self):
        contents = self.root / "Example.app/Contents"
        workspace = contents / "Resources/Workspace"
        subprocess.run(["bash", ROOT / "mac/Local/package.sh", workspace], check=True)
        self.assertFalse((workspace / "r2_native.py").exists())
        marker = workspace / "blood-engine"
        marker.write_bytes(b"drift\n")
        target = contents / "Helpers/drift"
        target.parent.mkdir()
        request = self.request()

        def invoke(action, status=0):
            result = subprocess.run(
                [sys.executable, "-ISB", workspace / "scripts/astra_folder.py",
                 "--store", self.store, "--json"],
                env={"PATH": "/nonexistent", "DRIFT_BIN": "/absent", "TMPDIR": str(self.root),
                     "ASTRA_R2_SOCKET": "/absent", "DRIFT_S3_BRIDGE": "/absent"},
                input=json.dumps(action).encode() + b"\n",
                capture_output=True,
                timeout=20,
            )
            self.assertEqual(result.returncode, status, result.stderr)
            return json.loads(result.stdout.splitlines()[-1])

        self.assertIn("error", invoke(request, 1))
        target.symlink_to(BIN)
        self.assertIn("error", invoke(request, 1))
        target.unlink()
        self.assertEqual(self.repo.head("main")[0], self.base)
        shutil.copy2(BIN, target)
        tip = invoke(request)["result"]["commit"]
        self.assertEqual(invoke(self.verify(tip))["result"]["manifest"], request["manifest"])

    @unittest.skipUnless(MOTO, "optional in-process Moto and boto3")
    def test_r2_relay_and_cancellation_immediately_before_conditional_put(self):
        import boto3
        import moto
        from botocore.config import Config

        stop = threading.Event()
        with (
            patch.dict(os.environ, {"AWS_CONFIG_FILE": os.devnull,
                                    "AWS_SHARED_CREDENTIALS_FILE": os.devnull,
                                    "AWS_EC2_METADATA_DISABLED": "true"}, clear=True),
            moto.mock_aws(),
        ):
            client = boto3.client(
                "s3", region_name="us-east-1", config=Config(retries={"total_max_attempts": 1})
            )
            client.create_bucket(Bucket="desktop-native-test")
            store = S3Store("desktop-native-test", "private", client=client)
            self.repo = Repo(store)
            self.base = self.repo.push("main", self.seed).id
            request = self.request()

            def cancel_after_pack(event):
                if event["bytes"] == 7 and not event["files"]:
                    stop.set()

            with r2_native.transport(store), self.assertRaisesRegex(folder.FolderError, "cancelled"):
                folder.run(self.repo, request, cancel_after_pack, cancelled=stop.is_set, native=BIN)
            self.assertTrue(stop.is_set())
            commits = client.list_objects_v2(Bucket=store.bucket, Prefix="private/commits/")
            self.assertEqual(commits["KeyCount"], 1)
            stop.clear()

            def cancel_at_ref(params, **_):
                if params["Key"] == "private/refs/main":
                    stop.set()

            event = "before-parameter-build.s3.PutObject"
            # Stop after the pre-publication source scan. The final SDK send
            # guard must still veto the ref write.
            client.meta.events.register_last(event, cancel_at_ref)
            with r2_native.transport(store), self.assertRaisesRegex(folder.FolderError, "cancelled"):
                folder.run(self.repo, request, cancelled=stop.is_set, native=BIN)
            self.assertTrue(stop.is_set())
            self.assertEqual(self.repo.head("main")[0], self.base)
            client.meta.events.unregister(event, cancel_at_ref)

            def change_at_ref(params, **_):
                if params["Key"] == "private/refs/main":
                    self.tool.write_bytes(b"changed")

            client.meta.events.register_first(event, change_at_ref)
            with r2_native.transport(store), self.assertRaisesRegex(folder.FolderError, "changed"):
                folder.run(self.repo, request, native=BIN)
            self.assertEqual(self.repo.head("main")[0], self.base)
            client.meta.events.unregister(event, change_at_ref)
            self.tool.write_bytes(b"command")
            self.repo.fork(self.base, "parallel")
            unrelated = self.repo.push("parallel", self.seed, base=self.base).id

            def substitute_at_ref(params, **_):
                if params["Key"] == "private/refs/main":
                    params["Body"] = unrelated.encode("ascii")

            client.meta.events.register_first(event, substitute_at_ref)
            with r2_native.transport(store), self.assertRaises(folder.FolderError):
                folder.run(self.repo, request, native=BIN)
            self.assertEqual(self.repo.head("main")[0], self.base)
            client.meta.events.unregister(event, substitute_at_ref)
            with r2_native.transport(store):
                self.roundtrip()


if __name__ == "__main__":
    unittest.main()
