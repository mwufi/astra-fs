"""Exercise stdin grants, private native sockets and signed SDK requests against in-memory Moto."""

import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "examples/agent-worktree"))
import demo

BINARY = Path(os.getenv("DRIFT_BIN", "./drift")).resolve()
BUCKET, PREFIX = "fixture-agent", "jobs/1"
ENDPOINT = "https://" + "a" * 32 + ".r2.cloudflarestorage.com"
PROFILE = dict(bucket=BUCKET, prefix=PREFIX, endpoint=ENDPOINT, initialize=False,
               accessKeyId="synthetic-agent", secretAccessKey="synthetic-secret")
READ, WRITE = "fixture-read", "fixture-write"


@unittest.skipUnless(os.getenv("DRIFT_TEST_MOTO") == "1", "opt-in isolated Moto SDK")
class Session(unittest.TestCase):
    def setUp(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        self.home = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        self.env = dict(PATH=os.defpath, HOME=str(self.home), TMPDIR=str(self.home),
                        GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1",
                        AWS_CONFIG_FILE=os.devnull, AWS_SHARED_CREDENTIALS_FILE=os.devnull,
                        AWS_EC2_METADATA_DISABLED="true", AWS_DEFAULT_REGION="us-east-1")
        stack.enter_context(patch.dict(os.environ, self.env, clear=True))
        import boto3
        from botocore.httpsession import URLLib3Session
        from moto import mock_aws

        # No listener, DNS or live HTTP. Inspect the signed request after the
        # real endpoint guard, then route it to Moto's in-process AWS stub.
        self.calls, self.requests = [], []
        stack.enter_context(patch.object(URLLib3Session, "send", self.send))
        stack.enter_context(mock_aws())
        self.admin = stack.enter_context(contextlib.closing(boto3.client("s3")))
        self.admin.create_bucket(Bucket=BUCKET)
        self.admin.put_object(Bucket=BUCKET, Key="jobs/10/refs/main", Body=b"sibling")
        seed = self.home / "seed"
        subprocess.run([sys.executable, "-IB", demo.__file__, "start", seed, "--bin", BINARY],
                       env=self.env, check=True, stdout=subprocess.DEVNULL, timeout=35)
        for p in (seed / "store").rglob("*"):
            if p.is_file():
                key = PREFIX + "/" + p.relative_to(seed / "store").as_posix()
                self.admin.put_object(Bucket=BUCKET, Key=key, Body=p.read_bytes())

    def send(self, request):
        from botocore.awsrequest import AWSResponse
        from moto.core.botocore_stubber import MockRawResponse
        from moto.core.models import botocore_stubber

        self.requests.append(request.url)
        key = request.url.removeprefix(f"{ENDPOINT}/{BUCKET}/{PREFIX}/")
        self.assertRegex(key, r"^(refs/main|(?:packs|pages|commits)/[a-f0-9]{2}/[a-f0-9]{64})$")
        token = request.headers.get("X-Amz-Security-Token")
        self.assertIn(token, (READ.encode(), WRITE.encode()))
        self.assertIn(request.method, ("GET", "PUT"))
        if request.method == "PUT" and token == READ.encode():
            self.calls.append(("DENIED", key, 0, None))
            return AWSResponse(request.url, 403, {"content-length": "0"}, MockRawResponse(b""))
        if request.method == "PUT":
            condition = "If-Match" if key == "refs/main" else "If-None-Match"
            self.assertTrue(request.headers.get(condition))
        request.url = request.url.replace(ENDPOINT, "https://s3.amazonaws.com", 1)
        response = botocore_stubber("before-send.s3", request)
        size = response.headers["Content-Length"] if request.method == "GET" else request.headers["Content-Length"]
        self.calls.append((request.method, key, int(size), request.headers.get("Range")))
        return response

    def invoke(self, action, job, token, *flags, status=0, prefix=PREFIX):
        self.calls.clear()
        self.requests.clear()
        read, write = os.pipe()
        with os.fdopen(write, "wb") as pipe:
            pipe.write(json.dumps(dict(PROFILE, prefix=prefix, sessionToken=token)).encode() + b"\n")
        args = ["demo.py", action, str(job), "--bin", str(BINARY), "--r2", *flags]
        out, err = io.StringIO(), io.StringIO()
        with (os.fdopen(read) as stream, patch.object(sys, "stdin", stream),
              patch.object(sys, "argv", args), patch.dict(os.environ, self.env, clear=True),
              contextlib.redirect_stdout(out), contextlib.redirect_stderr(err),
              patch.object(subprocess, "run", wraps=subprocess.run) as children):
            try:
                code = demo.main()
            finally:
                for call in children.call_args_list:
                    self.assertEqual(call.kwargs["stdin"], subprocess.DEVNULL)
                    if call.args[0][0] == "git":
                        self.assertNotIn("ASTRA_R2_SOCKET", call.kwargs["env"])
                for secret in (PROFILE["accessKeyId"], PROFILE["secretAccessKey"], READ, WRITE):
                    self.assertNotIn(secret, out.getvalue() + err.getvalue() + repr(children.call_args_list))
                    for p in job.rglob("*"):
                        if p.is_file():
                            self.assertNotIn(secret.encode(), p.read_bytes())
        self.assertEqual(code, status)
        self.assertEqual(len(self.calls), len(self.requests))
        return json.loads(out.getvalue())

    def edit(self, job, data):
        (job / "work" / demo.EDIT).write_bytes(data)
        subprocess.run(["git", "-C", job / "work", "--git-dir", job / "private/repo.git",
                        "--work-tree", job / "work", "-c", "user.name=agent",
                        "-c", "user.email=agent@example.invalid", "commit", "-qam", "forecast"],
                       env=self.env, check=True, timeout=10)

    def test_granted_checkout_and_racing_writer(self):
        a, b = self.home / "a", self.home / "b"
        base = self.invoke("start", a, READ)
        self.assertEqual(base["resolve"], {"gets": 1, "get_bytes": 64})
        self.assertFalse((a / "store").exists())
        self.assertEqual(len(self.calls), 6)
        self.assertEqual(sum(c[2] for c in self.calls), 64 + base["planning"]["get_bytes"]
                         + base["checkout"]["get_bytes"])
        self.assertEqual([c[3] for c in self.calls if c[1].startswith("packs/")], [b"bytes=0-29"])
        self.assertEqual(self.invoke("start", b, READ)["pin"], base["pin"])
        self.edit(a, b"Rain\n")
        self.edit(b, b"Sunny\n")
        with self.assertRaisesRegex(RuntimeError, "private session"):
            self.invoke("publish", a, WRITE, prefix="jobs/10")
        self.assertFalse(self.requests)
        with self.assertRaisesRegex(RuntimeError, "private session"):
            self.invoke("publish", a, READ)
        self.assertEqual(self.calls[-1][0], "DENIED")
        winner = self.invoke("publish", a, WRITE)
        self.assertEqual(winner["status"], "published")
        self.assertEqual([c[1].split("/")[0] for c in self.calls if c[0] == "PUT"],
                         ["packs", "pages", "commits", "refs"])
        self.assertEqual([c[2] for c in self.calls if c[1].startswith("packs/")], [5])
        self.assertEqual(sum(c[2] for c in self.calls if c[0] == "GET"),
                         128 + base["planning"]["get_bytes"])
        self.assertEqual(self.calls[-1][:3], ("PUT", "refs/main", 64))
        self.assertEqual(self.invoke("publish", b, WRITE, status=3)["status"], "conflict")
        self.assertEqual(self.calls, [("GET", "refs/main", 64, None)])
        self.assertEqual((b / "work" / demo.EDIT).read_bytes(), b"Sunny\n")
        fresh = self.home / "fresh"
        # Replacement splits the original contiguous files across two packs.
        rejected = self.invoke("start", self.home / "review", READ, status=3)
        self.assertEqual(rejected["exceeded"], ["gets"])
        self.assertFalse(any(c[1].startswith("packs/") for c in self.calls))
        reopened = self.invoke("start", fresh, READ, "--max-gets", "4")
        self.assertEqual(reopened["pin"], winner["commit"])
        self.assertEqual(reopened["checkout"], rejected["cold_total"])
        self.assertEqual((fresh / "work" / demo.EDIT).read_bytes(), b"Rain\n")

    def test_missing_token_stops_before_the_sdk(self):
        with self.assertRaisesRegex(RuntimeError, "private session"):
            self.invoke("start", self.home / "invalid", "")
        self.assertFalse(self.requests)

    def test_over_budget_reads_no_pack(self):
        job = self.home / "low"
        report = self.invoke("start", job, READ, "--max-get-bytes", "1", status=3)
        self.assertEqual(report["status"], "rejected")
        self.assertFalse((job / "work").exists())
        self.assertEqual(len(self.calls), 3)
        self.assertEqual(sum(c[2] for c in self.calls), 64 + report["metadata"]["get_bytes"])
        self.assertFalse(any(c[1].startswith("packs/") for c in self.calls))


if __name__ == "__main__":
    os.umask(0o077)
    if len(sys.argv) > 1 and not sys.argv[1].startswith("-"):
        BINARY = Path(sys.argv.pop(1)).resolve()
    unittest.main(verbosity=2)
