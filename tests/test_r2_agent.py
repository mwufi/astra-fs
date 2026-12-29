"""Temporary grant parser, native handoff and independent signature verification."""

import base64
import hashlib
import hmac
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]
from scripts import astra_r2
import gateway_s3
import r2

ACCOUNT = "a" * 32
PROFILE = dict(
    bucket=gateway_s3.BUCKET,
    endpoint=f"https://{ACCOUNT}.r2.cloudflarestorage.com",
    prefix="work/job-1",
    accessKeyId="synthetic-id",
    secretAccessKey="synthetic-secret",
    sessionToken="temporary",
    initialize=False,
)


def line(fields):
    return json.dumps(fields).encode() + b"\n"


class Input(unittest.TestCase):
    def test_grant_scope(self):
        self.assertEqual(astra_r2.session(io.BytesIO(line(PROFILE))), PROFILE)
        for change in (
            {"endpoint": "http://127.0.0.1"},
            {"endpoint": PROFILE["endpoint"] + ".example.org"},
            {"prefix": ""},
            {"prefix": "work/../outside"},
            {"sessionToken": ""},
            {"initialize": True},
        ):
            with self.assertRaises((ValueError, r2.UserError)):
                astra_r2.session(io.BytesIO(line(dict(PROFILE, **change))))
        for value in (b"", b"a" * 16384 + b"\n", b"[]\n", line(PROFILE).strip()):
            with self.assertRaises(ValueError):
                astra_r2.session(io.BytesIO(value))

    def test_session_errors_are_generic(self):
        bad = dict(PROFILE, sessionToken="")
        proc = subprocess.run(
            [sys.executable, "-IB", ROOT / "scripts/astra_r2.py", "--", "head", "main"],
            input=line(bad), capture_output=True, timeout=10,
        )
        self.assertEqual(proc.returncode, 1)
        self.assertFalse(proc.stdout)
        self.assertNotIn(bad["secretAccessKey"].encode(), proc.stderr)

    @unittest.skipUnless(sys.platform == "darwin", "Keychain wrapper requires macOS")
    def test_mac_grant(self):
        with tempfile.TemporaryDirectory() as work:
            harness = Path(work) / "issue.swift"
            harness.write_text("""
import Foundation
@main
struct Fixture {
    static func main() throws {
        let l = try R2Location(address: String(repeating: "a", count: 32),
                               bucket: "astra-gateway-test", prefix: "work/job-1")
        let secret = try R2Secret(id: "synthetic-id", secret: "synthetic-secret")
        let now = Date(timeIntervalSince1970: 1770000000)
        let read = try R2Grant.issue(secret, for: l, now: now)
        let write = try R2Grant.issue(secret, for: l, writable: true, seconds: 60, now: now)
        for key in [read, write] {
            try FileHandle.standardOutput.write(contentsOf: key.request(l))
        }
        precondition((try? R2Grant.issue(write, for: l)) == nil)
        precondition((try? R2Grant.issue(secret, for: l, seconds: 3601)) == nil)
        precondition((try? R2Grant.issue(secret, for: l, seconds: 59)) == nil)
    }
}
""")
            binary = Path(work) / "issue"
            subprocess.run(
                ["xcrun", "swiftc", "-parse-as-library", "-swift-version", "5",
                 ROOT / "mac/App/R2Account.swift", ROOT / "mac/App/R2Grant.swift",
                 harness, "-o", binary], check=True, timeout=120,
            )
            receipt = subprocess.check_output([binary], timeout=15)
        self.assertNotIn(PROFILE["secretAccessKey"].encode(), receipt)
        self.assertEqual(len(receipt.splitlines()), 2)
        for i, value in enumerate(receipt.splitlines(keepends=True)):
            grant = astra_r2.session(io.BytesIO(value))
            token = base64.b64decode(grant["sessionToken"], validate=True)
            self.assertTrue(token.startswith(b"jwt/"))
            jwt = token[4:]
            self.assertEqual(hashlib.sha256(jwt).hexdigest(), grant["secretAccessKey"])
            header, payload, sig = jwt.split(b".")
            expected = hmac.digest(PROFILE["secretAccessKey"].encode(), header + b"." + payload, "sha256")
            self.assertEqual(sig, base64.urlsafe_b64encode(expected).rstrip(b"="))
            self.assertEqual(json.loads(base64.urlsafe_b64decode(header + b"==")), {"typ": "JWT", "alg": "HS256"})
            fields = json.loads(base64.urlsafe_b64decode(payload + b"=="))
            self.assertEqual(fields, {
                "iss": PROFILE["accessKeyId"], "sub": ACCOUNT,
                "aud": PROFILE["endpoint"][8:], "bucket": PROFILE["bucket"],
                "iat": 1770000000, "exp": 1770000000 + (60 if i else 900),
                "actions": ["GetObject", "HeadObject"] + (["PutObject"] if i else []),
                "paths": {"prefixPaths": ["work/job-1/"], "objectPaths": []},
            })

    @unittest.skipUnless(os.getenv("DRIFT_TEST_MOTO") == "1" and os.getenv("DRIFT_BIN"),
                         "requires an isolated SDK and native binary")
    def test_direct_cross_process_publication(self):
        binary = Path(os.environ["DRIFT_BIN"]).resolve(strict=True)
        env = dict(PATH=os.defpath, HOME=os.devnull, AWS_ACCESS_KEY_ID="testing",
                   AWS_SECRET_ACCESS_KEY="testing", AWS_DEFAULT_REGION="us-east-1",
                   AWS_EC2_METADATA_DISABLED="true", AWS_CONFIG_FILE=os.devnull,
                   AWS_SHARED_CREDENTIALS_FILE=os.devnull)
        code = """
import re,sys
sys.path.insert(0,sys.argv.pop(1))
from scripts import astra_r2
import r2
r2.ENDPOINT = re.compile(r'http://127[.]0[.]0[.]1:[0-9]+')
sys.exit(astra_r2.main())
"""
        with patch.dict(os.environ, env, clear=True), gateway_s3.emulator() as (_, store, _), tempfile.TemporaryDirectory() as tmp:
            grant = line(dict(PROFILE, endpoint=store.meta.endpoint_url))
            def run(*args, success=True):
                call = subprocess.run([sys.executable, "-IB", "-c", code, ROOT, "--bin", binary, "--", *args],
                                      input=grant, capture_output=True, timeout=35)
                self.assertEqual(call.returncode == 0, success, call.stderr)
                self.assertNotIn(PROFILE["secretAccessKey"].encode(), call.stderr + call.stdout)
                return call.stdout

            data = bytes(range(256)) * 8192
            (Path(tmp) / "sample").write_bytes(data)
            pin = run("push", tmp).decode().strip()
            self.assertRegex(pin, re.compile("^[0-9a-f]{64}$"))
            self.assertEqual(run("head", "main").decode().strip(), pin)
            self.assertEqual(run("cat", pin, "sample", "--offset", "4000", "--length", "83"), data[4000:4083])
            run("head", "main", "--store", tmp, success=False)
            run("push", tmp, "--base", "0" * 64, success=False)
            self.assertEqual(run("head", "main").decode().strip(), pin)


if __name__ == "__main__":
    unittest.main()
