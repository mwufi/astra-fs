"""Exercise the operator probe with synthetic credentials and an isolated S3 emulator."""

import contextlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

import gateway_s3 as lab

from scripts import astra_storage_check as probe

OPTIONS = ["--s3-scratch", lab.STORE, "--write-scratch"]


class Consent(unittest.TestCase):
    def test_reject_before_sdk(self):
        cases = [[], OPTIONS[:2], OPTIONS[2:], OPTIONS[:2] + ["--write"]]
        for uri in (
            "s3://bucket",
            "s3://bucket/",
            "s3://bucket/a//b",
            "s3://bucket/../a",
            "s3://bucket/%2F",
            "s3://bucket/a?private",
            "s3://private@bucket/a",
            "s3://bucket/" + "a" * 900,
            "/tmp",
        ):
            cases.append(["--s3-scratch", uri, "--write-scratch"])
        with patch.object(probe, "client") as sdk:
            for args in cases:
                errors = io.StringIO()
                with self.subTest(args=args), contextlib.redirect_stderr(errors):
                    with self.assertRaises(SystemExit) as rejected:
                        probe.main(args)
                    self.assertEqual(rejected.exception.code, 2)
                    self.assertNotIn("private", errors.getvalue())
            sdk.assert_not_called()

    def test_no_cleartext_or_embedded_secrets(self):
        for url in (
            "http://example.invalid",
            "https://private@invalid",
            "https://invalid/?private",
        ):
            client = SimpleNamespace(meta=SimpleNamespace(endpoint_url=url))
            with patch.object(probe, "fixture") as create:
                with self.assertRaises(ValueError):
                    probe.check(client, lab.BUCKET, "unused", {})
                create.assert_not_called()

    def test_sdk_diagnostics_are_private(self):
        def broken():
            print("private", file=sys.stderr)
            raise RuntimeError("private")

        out, err = io.StringIO(), io.StringIO()
        with (
            patch.object(probe, "client", broken),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
        ):
            self.assertEqual(probe.main(OPTIONS), 1)
        self.assertEqual(json.loads(out.getvalue())["step"], "sdk")
        self.assertNotIn("private", out.getvalue() + err.getvalue())


@unittest.skipUnless(os.getenv("DRIFT_TEST_MOTO") == "1", "opt-in loopback Moto")
class Storage(unittest.TestCase):
    def setUp(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        self.home = stack.enter_context(tempfile.TemporaryDirectory())
        stack.enter_context(
            patch.dict(
                os.environ,
                PATH=os.defpath,
                HOME=self.home,
                TMPDIR=self.home,
                LANG="C.UTF-8",
                AWS_ACCESS_KEY_ID="private-test",
                AWS_SECRET_ACCESS_KEY="private-test",
                AWS_DEFAULT_REGION="us-east-1",
                AWS_EC2_METADATA_DISABLED="true",
                AWS_CONFIG_FILE=os.devnull,
                AWS_SHARED_CREDENTIALS_FILE=os.devnull,
                NO_PROXY="127.0.0.1",
                clear=True,
            )
        )
        import boto3

        stack.enter_context(patch.object(boto3, "DEFAULT_SESSION", None))
        self.meter, self.client, _ = stack.enter_context(lab.emulator())
        self.assertEqual(urlsplit(os.environ["AWS_ENDPOINT_URL_S3"]).hostname, "127.0.0.1")
        self.emulator = self.meter.app
        self.meter.app = self.observe

    def observe(self, env, start):
        method = env["REQUEST_METHOD"]
        path = env["PATH_INFO"]
        query = parse_qs(env["QUERY_STRING"])
        match = env.get("HTTP_IF_MATCH")
        create = env.get("HTTP_IF_NONE_MATCH")
        with self.meter.lock:
            self.calls.append((method, path, query, match, create))
            if match:
                self.updates += 1
                attempt = self.updates

        def reply(status, body=b""):
            start(status, [("Content-Length", str(len(body))), ("ETag", '"accepted"')])
            return [body]

        if self.mode == "occupied" and "prefix" in query:
            prefix = query["prefix"][0]
            return reply(
                "200 OK",
                (
                    f"<ListBucketResult><Prefix>{prefix}</Prefix><KeyCount>1</KeyCount>"
                    f"<IsTruncated>false</IsTruncated><Contents><Key>{prefix}refs/main</Key>"
                    "<Size>64</Size></Contents></ListBucketResult>"
                ).encode(),
            )
        if self.mode == "denied" and method == "GET" and path.endswith("/refs/main"):
            return reply(
                "403 Forbidden",
                b"<Error><Code>AccessDenied</Code><Message>private</Message></Error>",
            )
        if self.mode == "ignore-range":
            env.pop("HTTP_RANGE", None)
        if self.mode == "duplicate" and create and path.endswith("/refs/main"):
            if self.created:
                return reply("200 OK")
            self.created = True
        if self.mode == "lost-inventory" and "prefix" in query and self.updates:
            return reply("503 Service Unavailable")
        if match:
            # Both clients must reach the wire with the same ETag. Let Moto
            # evaluate conditions individually as in tests/gateway_s3.py.
            if attempt <= 2:
                self.gate.wait(timeout=5)
                if self.mode == "two-winners":
                    return reply("200 OK")
            elif self.mode == "stale":
                return reply("200 OK")
            with self.meter.serialize:
                return self.emulator(env, start)
        return self.emulator(env, start)

    def exercise(self, mode=""):
        self.mode, self.calls, self.updates = mode, [], 0
        self.created = False
        self.gate = threading.Barrier(2)
        result = subprocess.run(
            [sys.executable, "-I", "-B", probe.__file__, *OPTIONS],
            cwd=self.home,
            capture_output=True,
            timeout=45,
            check=False,
        )
        self.assertFalse(result.stderr)
        for private in ("private", self.home, lab.BUCKET, lab.PREFIX, "127.0.0.1"):
            self.assertNotIn(private.encode(), result.stdout)
        self.assertEqual(result.returncode, int(bool(mode)), result.stdout)
        report = json.loads(result.stdout)
        self.assertEqual(report["ok"], not mode)
        self.assertRegex(report["run"], "^astra-check-[a-f0-9]{32}$")
        prefix = f"{lab.PREFIX}/{report['run']}/"
        root = f"/{lab.BUCKET}"
        self.assertTrue(self.calls)
        for method, path, query, match, create in self.calls:
            if path == root:
                self.assertEqual(method, "GET")
                self.assertEqual(query["prefix"], [prefix])
                self.assertEqual(query["list-type"], ["2"])
                continue
            self.assertIn(method, ("GET", "PUT"))
            self.assertRegex(
                path,
                "^"
                + re.escape(root + "/" + prefix)
                + r"(refs/main|(packs|pages|commits)/[0-9a-f]{2}/[0-9a-f]{64})$",
            )
            if method == "PUT":
                if match:
                    self.assertTrue(path.endswith("/refs/main"))
                    self.assertIsNone(create)
                else:
                    self.assertEqual(create, "*")
        return report

    def test_writes_are_isolated_and_conditional(self):
        report = self.exercise()
        self.assertEqual(report["step"], "complete")
        self.assertEqual(report["missing_http"], 404)
        self.assertEqual((report["range_http"], report["range_bytes"]), (206, 8))
        self.assertEqual(report["winners"], 1)
        self.assertEqual((report["create_http"], report["winner_http"]), (200, 200))
        for field in ("duplicate_http", "loser_http", "stale_http"):
            self.assertEqual(report[field], 412)
        updates = [match for _, _, _, match, _ in self.calls if match]
        self.assertEqual(len(updates), 3)
        self.assertEqual(len(set(updates)), 1)
        self.assertEqual(report["previous_ref_bytes"], 64)
        self.assertEqual(report["objects_left"], 10)
        listing = self.client.list_objects_v2(
            Bucket=lab.BUCKET, Prefix=f"{lab.PREFIX}/{report['run']}/"
        )
        self.assertEqual(report["bytes_left"], sum(i["Size"] for i in listing["Contents"]))
        self.assertNotEqual(report["run"], self.exercise()["run"])

    def test_abort_before_writes(self):
        for mode, step in (("occupied", "empty_prefix"), ("denied", "missing_key")):
            with self.subTest(mode=mode):
                report = self.exercise(mode)
                self.assertEqual(report["step"], step)
                self.assertTrue(all(call[0] == "GET" for call in self.calls))
                self.assertIsNone(report["bytes_left"])
                if mode == "denied":
                    self.assertEqual(report["error_http"], 403)

    def test_incompatible_storage_reports_retained_data(self):
        report = self.exercise("ignore-range")
        self.assertEqual((report["step"], report["range_http"]), ("byte_range", 200))
        self.assertGreater(report["bytes_left"], probe.FRAME)
        report = self.exercise("two-winners")
        self.assertEqual((report["step"], report["winners"]), ("competing_updates", 2))
        self.assertEqual(report["objects_left"], 10)

    def test_reject_accepted_duplicate_or_stale_ref(self):
        for mode, step in (("duplicate", "duplicate_create"), ("stale", "stale_update")):
            with self.subTest(mode=mode):
                report = self.exercise(mode)
                self.assertEqual(report["step"], step)
                self.assertEqual(report[mode + "_http"], 200)
                self.assertEqual(report["objects_left"], 10)

    def test_inventory_failure_reports_unknown_size(self):
        report = self.exercise("lost-inventory")
        self.assertEqual(report["step"], "inventory")
        self.assertIsNone(report["bytes_left"])
        self.assertIsNone(report["objects_left"])


if __name__ == "__main__":
    unittest.main()
