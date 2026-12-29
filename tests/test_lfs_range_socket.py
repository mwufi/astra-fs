"""Pinned LFS range reads over the real private Unix socket, with no live network."""

import contextlib
import hashlib
import json
import os
from pathlib import Path
import shlex
import socket
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "mac/Local")]
from reference.driftfs.store import S3Store
import r2_native

SCRIPT = ROOT / "examples/lfs-range/read.py"
BUCKET, PREFIX = "astra-range-test", "jobs/private"
URI = f"s3://{BUCKET}/{PREFIX}"
FRAME = 128 << 10
DATA = hashlib.shake_256(b"driftfs chunk test v1").digest(1 << 20)
OID = hashlib.sha256(DATA).hexdigest()
MARKER = "ambient-fixture-ignored"


class SocketRange(unittest.TestCase):
    def setUp(self):
        # Keep sockaddr_un paths short even under a long default macOS TMPDIR.
        tmp = tempfile.TemporaryDirectory(dir="/tmp")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.env = dict(PATH=os.defpath, HOME=str(self.root), TMPDIR=str(self.root),
                        AWS_EC2_METADATA_DISABLED="true", AWS_CONFIG_FILE=os.devnull,
                        AWS_SHARED_CREDENTIALS_FILE=os.devnull, BOTO_CONFIG=os.devnull)
        self.pointer = self.root / "asset.pointer"
        self.pointer.write_text("version https://git-lfs.github.com/spec/v1\n"
                                f"oid sha256:{OID}\nsize {len(DATA)}\n")
        self.output = self.root / "excerpt"
        self.binary = self.root / "test-drift"
        self.pin = "0" * 64

    def read(self, sock=None, *, extra=(), success=False):
        env = dict(self.env, DRIFT_BIN=str(self.binary), ASTRA_LFS_STORE=URI,
                   AWS_ACCESS_KEY_ID=MARKER, AWS_SECRET_ACCESS_KEY=MARKER,
                   AWS_SESSION_TOKEN=MARKER, AWS_ENDPOINT_URL_S3=MARKER,
                   DRIFT_S3_BRIDGE=str(self.binary), DRIFT_CACHE=str(self.root / "cache"),
                   ASTRA_R2_PACK_PUTS="invalid")
        if sock is not None:
            env["ASTRA_R2_SOCKET"] = str(sock)
        proc = subprocess.run(
            [sys.executable, "-IB", SCRIPT, self.pointer, "--commit", self.pin,
             "--offset", str(FRAME - 4), "--length", "9", "-o", self.output, *extra],
            env=env, capture_output=True, timeout=30, stdin=subprocess.DEVNULL,
        )
        for value in (MARKER, URI, str(sock) if sock else ""):
            if value:
                self.assertNotIn(value.encode(), proc.stdout + proc.stderr)
        self.assertFalse((self.root / "cache").exists())
        self.assertFalse(list(self.root.glob(".astra-part-*")))
        if success:
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertFalse(proc.stderr)
            return json.loads(proc.stdout)
        self.assertNotEqual(proc.returncode, 0)
        self.assertFalse(proc.stdout)
        self.assertTrue(proc.stderr)
        self.assertNotIn(b"Traceback", proc.stderr)
        self.assertFalse(os.path.lexists(self.output))

    def test_unsafe_stores_and_sockets_never_launch_a_native_reader(self):
        trap = self.root / "started"
        self.binary.write_text(f"#!/bin/sh\n: > {shlex.quote(str(trap))}\nexit 1\n")
        self.binary.chmod(0o700)
        private = self.root / "private"
        private.mkdir(mode=0o700)
        path = private / "r2.sock"
        alias = private / "alias"
        alias.symlink_to(path)
        with socket.socket(socket.AF_UNIX) as server:
            server.bind(str(path))
            path.chmod(0o600)
            for sock in (None, "relative.sock", self.pointer, alias, private / "missing", str(path) + "/"):
                self.read(sock)
            for bad in (f"s3://{BUCKET}", f"s3://{MARKER}@{BUCKET}/x", URI + "/../x",
                        URI + "/", URI + "//x", URI + "?token=" + MARKER, URI + "#frag",
                        URI + "%2Fother", URI + "\nother", "https://example.invalid"):
                self.read(path, extra=("--store", bad))
            self.read(path, extra=("--secret", MARKER))
            path.chmod(0o660)
            self.read(path)
            path.chmod(0o600)
            private.chmod(0o755)
            self.read(path)
        self.assertFalse(trap.exists())

    @unittest.skipUnless(os.getenv("DRIFT_TEST_MOTO") == "1" and os.getenv("DRIFT_BIN"),
                         "requires DRIFT_TEST_MOTO=1, Moto and DRIFT_BIN")
    def test_two_frame_request_is_pinned_and_scoped_even_after_main_moves(self):
        binary = Path(os.environ["DRIFT_BIN"]).resolve(strict=True)
        self.binary.write_text(
            "#!/bin/sh\n"
            'test -z "$AWS_ACCESS_KEY_ID$AWS_SECRET_ACCESS_KEY$AWS_SESSION_TOKEN$AWS_ENDPOINT_URL_S3'
            '$DRIFT_S3_BRIDGE$DRIFT_CACHE$ASTRA_R2_PACK_PUTS" || exit 91\n'
            f'exec {shlex.quote(str(binary))} "$@"\n'
        )
        self.binary.chmod(0o700)
        seed, source = self.root / "seed", self.root / "source"
        seed.mkdir()
        source.write_bytes(DATA)
        with contextlib.ExitStack() as stack:
            stack.enter_context(patch.dict(os.environ, self.env, clear=True))
            import boto3
            from botocore.config import Config
            from botocore.httpsession import URLLib3Session
            from moto import mock_aws

            stack.enter_context(patch.object(URLLib3Session, "send", side_effect=AssertionError("network")))
            stack.enter_context(mock_aws())
            client = stack.enter_context(contextlib.closing(boto3.session.Session().client(
                "s3", region_name="us-east-1", config=Config(retries={"total_max_attempts": 1}))))
            client.create_bucket(Bucket=BUCKET)
            store = S3Store(BUCKET, PREFIX, client=client)
            with r2_native.transport(store) as sock:
                def drift(*args):
                    return subprocess.check_output([binary, "--store", URI, *args],
                                                   stdin=subprocess.DEVNULL, timeout=30).decode().strip()

                base = drift("push", seed)
                self.pin = drift("lfs-put", OID, source, "--base", base)
                self.assertNotEqual(self.pin, drift("push", seed, "--base", self.pin))
                requests, lengths = [], []

                def record(model, params, **_):
                    requests.append((model.name, params["Bucket"], params["Key"], params.get("Range")))

                def count(parsed, **_):
                    lengths.append(parsed["ContentLength"])

                client.meta.events.register("before-parameter-build.s3", record)
                client.meta.events.register("after-call.s3.GetObject", count)
                self.read(sock, extra=("--store", URI + "-other"))
                self.assertEqual(requests, [])
                sample = DATA[FRAME - 4:FRAME + 5]
                digest = hashlib.sha256(sample).hexdigest()
                receipt = self.read(sock, extra=("--range-sha256", digest), success=True)
                self.assertEqual(self.output.read_bytes(), sample)
                self.assertEqual(receipt["commit"], self.pin)
                self.assertFalse(receipt["full_oid_verified"])
                self.assertEqual(receipt["range_sha256"], digest)
                self.assertEqual(receipt["packs"], dict(gets=2, get_bytes=2 * FRAME))
                self.assertEqual(receipt["total"], dict(gets=6, get_bytes=sum(lengths)))
                self.assertEqual(len(requests), 6)
                self.assertTrue(all(op == "GetObject" and bucket == BUCKET and key.startswith(PREFIX + "/")
                                    for op, bucket, key, _ in requests))
                self.assertEqual([key.split("/")[-3] for _, _, key, _ in requests],
                                 ["commits", "pages"] * 2 + ["packs", "packs"])
                self.assertEqual([r[-1] for r in requests], [None] * 4 + [
                    f"bytes=0-{FRAME - 1}", f"bytes={FRAME}-{2 * FRAME - 1}"])
                self.output.unlink()
                self.read(sock, extra=("--store", URI, "--range-sha256", "0" * 64))
                # Deny the second frame after Blood has already read the first.
                # Neither a partial output nor a provider diagnostic may escape.
                denied = []

                def deny_second(params, **_):
                    if params.get("Range") == f"bytes={FRAME}-{2 * FRAME - 1}":
                        denied.append(params["Key"])
                        raise PermissionError(MARKER)

                client.meta.events.register("before-parameter-build.s3.GetObject", deny_second)
                self.read(sock)
                self.assertEqual(denied, [f"{PREFIX}/packs/{OID[:2]}/{OID}"])
            self.read(sock)  # The helper removed its private session directory.


if __name__ == "__main__":
    unittest.main()
