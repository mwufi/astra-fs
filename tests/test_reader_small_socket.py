"""Use DRIFT_TEST_MOTO=1 and DRIFT_BIN to verify real socket requests without live S3."""

import contextlib
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests"), str(ROOT / "mac/Local")]
from bench_reader_small import BatchEngine, batch
from bridges.mount import _Stream
from reference.driftfs.layout import digest, key
from reference.driftfs.repo import Repo
from reference.driftfs.store import S3Store
import r2_native


@unittest.skipUnless(os.getenv("DRIFT_TEST_MOTO") == "1" and os.getenv("DRIFT_BIN"),
                     "requires DRIFT_TEST_MOTO=1, Moto and DRIFT_BIN")
class SmallReaderSocket(unittest.TestCase):
    def test_batch_stays_pinned_and_skips_unselected_pack_bytes(self):
        binary = Path(os.environ["DRIFT_BIN"]).resolve(strict=True)
        with contextlib.ExitStack() as stack:
            home = stack.enter_context(tempfile.TemporaryDirectory())
            env = dict(PATH=os.defpath, HOME=home, TMPDIR=home, AWS_EC2_METADATA_DISABLED="true",
                       AWS_CONFIG_FILE=os.devnull, AWS_SHARED_CREDENTIALS_FILE=os.devnull,
                       BOTO_CONFIG=os.devnull)
            stack.enter_context(patch.dict(os.environ, env, clear=True))
            import boto3
            from botocore.config import Config
            from botocore.httpsession import URLLib3Session
            from moto import mock_aws

            # Block real HTTP even if a request escapes the in-process stub.
            stack.enter_context(patch.object(URLLib3Session, "send", side_effect=AssertionError("network")))
            stack.enter_context(mock_aws())
            client = stack.enter_context(contextlib.closing(boto3.session.Session().client(
                "s3", region_name="us-east-1", config=Config(retries={"total_max_attempts": 1}))))
            bucket, prefix = "astra-small-reader", "private/jobs"
            client.create_bucket(Bucket=bucket)
            store = S3Store(bucket, prefix, client=client)
            repo = Repo(store, workers=1)
            empty = Path(home) / "empty"
            empty.mkdir()
            base = repo.push("main", empty)
            body = bytes(range(131))
            pack = digest(body)
            repo.io.put(key("packs", pack), body)
            files = {
                f"f{i:03d}": dict(kind="file", mode=0o600, mtime=0, size=1,
                                 chunks=[[digest(bytes([i])), 1, pack, i, len(body), []]])
                for i in range(len(body))
            }
            pin = repo.publish("main", base.id, dict(base.entries, **files), {})
            engine = BatchEngine(binary, f"s3://{bucket}/{prefix}")
            engine.reader_stderr = subprocess.DEVNULL
            stack.enter_context(r2_native.transport(store))
            view = stack.enter_context(contextlib.closing(_Stream(engine, "main", False, False, 20)))
            self.assertEqual(view.id, pin.id)
            moved = repo.publish("main", pin.id, base.entries, {})
            self.assertNotEqual(moved.id, pin.id)

            requests = []

            def record(model, params, **_):
                requests.append((model.name, params.get("Bucket"), params.get("Key"), params.get("Range")))

            def expected(span):
                return "GetObject", bucket, f"{prefix}/{key('packs', pack)}", f"bytes={span}"

            client.meta.events.register("before-parameter-build.s3", record)
            order = [4, 1, 0, 130]
            wanted = {f"f{i:03d}": bytes([i]) for i in order}
            self.assertEqual(batch(view, list(wanted)), wanted)
            self.assertEqual(requests, [expected("0-1"), expected("4-4"), expected("130-130")])

            # Refusal happens before the first SDK call. The same connection
            # still serves an ordinary DRIFT/1 request from the original pin.
            requests.clear()
            with self.assertRaisesRegex(ValueError, "incorrect batch length"):
                batch(view, [f"f{i:03d}" for i in range(0, 130, 2)])
            self.assertEqual(requests, [])
            self.assertEqual(view.read("f003", 0, 1), b"\x03")
            self.assertEqual(requests, [expected("3-3")])


if __name__ == "__main__":
    unittest.main()
