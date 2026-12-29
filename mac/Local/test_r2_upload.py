"""Real native imports against a synthetic, instrumented R2 session."""

import hashlib
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from bench_r2_upload import URI, DelayedSDK, fixture, r2_native

BINARY = os.getenv("DRIFT_BIN")
PRIVATE = "private-test-token"


class Window(unittest.TestCase):
    def test_explicit_bounded_opt_in(self):
        with tempfile.TemporaryDirectory() as tmp:
            sdk = DelayedSDK(Path(tmp).resolve(strict=True))
            for value in (0, -1, 5, "4", True, 1.5):
                with self.assertRaises(ValueError), r2_native.transport(sdk.store, pack_puts=value):
                    self.fail("invalid upload window accepted")
            with patch.dict(os.environ, ASTRA_R2_PACK_PUTS="4"), r2_native.transport(sdk.store):
                self.assertNotIn("ASTRA_R2_PACK_PUTS", os.environ)


@unittest.skipUnless(BINARY, "requires a native Blood engine")
class NativeUploads(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve(strict=True)
        self.sdk = DelayedSDK(root)
        self.source = fixture(root, 7)
        self.cmd = [
            Path(BINARY).resolve(strict=True),
            "--store",
            URI,
            "import",
            self.source,
            "asset",
            "--base",
            self.sdk.base,
        ]

    def execute(self, expected, width=4):
        with r2_native.transport(self.sdk.store, pack_puts=width):
            result = subprocess.run(self.cmd, check=False, capture_output=True, timeout=30)
        self.assertNotIn(PRIVATE.encode(), result.stderr + result.stdout)
        self.assertEqual(result.returncode, expected, result.stderr)
        self.assertEqual(self.sdk.active, 0)
        self.assertLessEqual(self.sdk.peak, width)
        if expected:
            self.assertFalse(result.stdout)
        return result

    def uncommitted(self):
        self.assertTrue(self.sdk.writes)
        self.assertEqual({kind for kind, _ in self.sdk.writes}, {"packs"})
        self.assertEqual(self.sdk.disk.get("refs/main"), self.sdk.base.encode())

    def test_invalid_native_limit_fails_before_connecting(self):
        with r2_native.transport(self.sdk.store):
            for value in ("", "0", "5", PRIVATE):
                with patch.dict(os.environ, ASTRA_R2_PACK_PUTS=value):
                    result = subprocess.run(self.cmd, check=False, capture_output=True, timeout=10)
                self.assertEqual(result.returncode, 1)
                self.assertNotIn(PRIVATE.encode(), result.stderr)
                self.assertIn(b"1 to 4", result.stderr)
        self.assertFalse(self.sdk.writes)

    def test_overlap_and_final_partial_window_before_metadata_and_cas(self):
        upload = self.sdk.upload
        full = threading.Barrier(4, timeout=10)

        def overlap(key, body):
            if not self.sdk.completed:
                full.wait()
            upload(key, body)

        self.sdk.upload = overlap
        result = self.execute(0)
        self.assertEqual(self.sdk.peak, 4)
        self.assertEqual([k for k, _ in self.sdk.writes[:7]], ["packs"] * 7)
        self.assertEqual(self.sdk.writes[7:], [("pages", 7), ("commits", 7), ("refs", 7)])
        self.assertEqual(self.sdk.disk.get("refs/main"), result.stdout.strip())

    def test_lost_pack_ack_prevents_metadata_and_publication(self):
        upload = self.sdk.upload
        target = hashlib.sha256((self.source / "part-000006").read_bytes()).hexdigest()

        def lose_last(key, body):
            upload(key, body)
            if key.endswith(target):
                raise TimeoutError(PRIVATE)

        self.sdk.upload = lose_last
        result = self.execute(1)
        self.assertIn(b"S3 transport error", result.stderr)
        self.assertEqual(len(self.sdk.writes), 7)
        self.uncommitted()

    def test_failed_first_window_stops_submissions(self):
        def fail(key, body):
            raise PermissionError(PRIVATE)

        self.sdk.upload = fail
        self.execute(1)
        self.assertLessEqual(len(self.sdk.writes), 4)
        self.uncommitted()

    def test_existing_pack_must_match_after_412(self):
        def wrong_duplicate(key, body):
            self.sdk.disk.put(key, b"other bytes")
            error = RuntimeError(PRIVATE)
            error.response = {
                "ResponseMetadata": {"HTTPStatusCode": 412},
                "Error": {"Code": "PreconditionFailed"},
            }
            raise error

        self.sdk.upload = wrong_duplicate
        self.execute(1)
        self.assertGreater(self.sdk.downloaded, 0)
        self.uncommitted()

    def test_throttled_pack_retries_only_the_rejected_bytes(self):
        upload = self.sdk.upload
        target = hashlib.sha256((self.source / "part-000002").read_bytes()).hexdigest()
        attempts = []

        def throttle(key, body):
            if key.endswith(target):
                attempts.append(hashlib.sha256(body).hexdigest())
                if len(attempts) == 1:
                    error = RuntimeError(PRIVATE)
                    error.response = {"ResponseMetadata": {"HTTPStatusCode": 429}}
                    raise error
            upload(key, body)

        self.sdk.upload = throttle
        with patch("reference.driftfs.store.sleep") as delay:
            self.execute(0)
        delay.assert_called_once()
        self.assertEqual(attempts, [target, target])
        self.assertEqual(self.sdk.writes.count(("refs", 7)), 1)

    def test_cancel_during_upload_does_not_drain_into_publication(self):
        uploading = threading.Event()
        release = threading.Event()

        def pause(key, body):
            if self.sdk.active == 4:
                uploading.set()
            if not release.wait(15):
                raise TimeoutError(PRIVATE)
            self.sdk.disk.put(key, body)

        self.sdk.upload = pause
        with (
            r2_native.transport(self.sdk.store, pack_puts=4),
            subprocess.Popen(self.cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as child,
        ):
            try:
                self.assertTrue(uploading.wait(10))
                child.terminate()
                out, err = child.communicate(timeout=5)
                self.assertLess(child.returncode, 0)
                self.assertFalse(out + err)
            finally:
                if child.poll() is None:
                    child.kill()
                release.set()
        self.assertEqual(len(self.sdk.writes), 4)
        self.uncommitted()

    def test_lost_cas_ack_is_not_replayed(self):
        put = self.sdk.put_object

        def lose_ref(**kwargs):
            result = put(**kwargs)
            if kwargs["Key"].endswith("/refs/main"):
                raise TimeoutError(PRIVATE)
            return result

        self.sdk.put_object = lose_ref
        result = self.execute(1, width=2)
        self.assertIn(b"Check branch", result.stderr)
        self.assertEqual(self.sdk.writes.count(("refs", 7)), 1)
        self.assertNotEqual(self.sdk.disk.get("refs/main"), self.sdk.base.encode())

    def test_competing_writer_wins_after_pack_uploads(self):
        put = self.sdk.put_object
        winner = b"a" * 64

        def race(**kwargs):
            if kwargs["Key"].endswith("/refs/main"):
                self.sdk.disk.cas("refs/main", self.sdk.etag, winner)
            return put(**kwargs)

        self.sdk.put_object = race
        self.execute(3, width=3)
        self.assertEqual(self.sdk.writes.count(("refs", 7)), 1)
        self.assertEqual(self.sdk.disk.get("refs/main"), winner)


if __name__ == "__main__":
    unittest.main()
