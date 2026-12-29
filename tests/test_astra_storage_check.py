"""Exercise the operator probe with synthetic credentials and an isolated S3 emulator."""

import contextlib
import hashlib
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
from unittest.mock import Mock, call, patch
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

import gateway_s3 as lab

from reference.driftfs import store
from scripts import astra_storage_check as probe

OPTIONS = ["--s3-scratch", lab.STORE, "--write-scratch"]


def rejection(status, code, headers=None):
    exc = RuntimeError("private")
    exc.response = {
        "ResponseMetadata": {"HTTPStatusCode": status, "HTTPHeaders": headers or {}},
        "Error": {"Code": code},
    }
    return exc


class ConditionalWrites(unittest.TestCase):
    def setUp(self):
        self.client = Mock()
        self.storage = store.S3Store(lab.BUCKET, lab.PREFIX, client=self.client)
        self.throttle = rejection(429, "SlowDown")
        self.stale = rejection(412, "PreconditionFailed")
        self.race = rejection(409, "ConditionalRequestConflict")
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        self.sleep = stack.enter_context(patch.object(store, "sleep"))
        stack.enter_context(patch.object(store.secrets, "randbelow", return_value=0))

    def test_retry_same_conditional_request(self):
        for tag, condition in ((None, {"IfNoneMatch": "*"}), ('"a"', {"IfMatch": '"a"'})):
            with self.subTest(tag=tag):
                self.client.reset_mock()
                self.sleep.reset_mock()
                self.client.put_object.side_effect = [
                    self.throttle,
                    rejection(429, "429", {"retry-after": "3"}),
                    {"ETag": '"b"'},
                ]
                self.assertEqual(self.storage.cas(probe.REF, tag, b"new"), '"b"')
                request = call(
                    Bucket=lab.BUCKET, Key=f"{lab.PREFIX}/{probe.REF}", Body=b"new", **condition
                )
                self.assertEqual(self.client.put_object.call_args_list, [request] * 3)
                self.assertEqual(self.sleep.call_args_list, [call(1), call(3)])
                self.client.get_object.assert_not_called()

    def test_conflict_after_throttle_never_refreshes_the_precondition(self):
        for error in (self.stale, self.race, rejection(404, "NoSuchKey")):
            with self.subTest(status=store.http_status(error)):
                self.client.reset_mock()
                self.client.put_object.side_effect = [self.throttle, error]
                with self.assertRaises(store.Conflict) as conflict:
                    self.storage.cas(probe.REF, '"old"', b"new")
                self.assertIs(conflict.exception.__cause__, error)
                self.assertEqual(
                    [c.kwargs["IfMatch"] for c in self.client.put_object.call_args_list],
                    ['"old"'] * 2,
                )
                self.client.get_object.assert_not_called()

    def test_only_explicit_429_is_retryable_and_budget_is_finite(self):
        for error, attempts in (
            (self.throttle, 3),
            (rejection(429, "429", {"retry-after": "3600"}), 1),
            (rejection(503, "SlowDown"), 1),
            (rejection(503, "PreconditionFailed"), 1),
            (rejection(403, "429"), 1),
            (rejection(400, "InvalidRequest"), 1),
            (ConnectionResetError(), 1),
        ):
            with self.subTest(status=store.http_status(error)):
                self.client.reset_mock()
                self.sleep.reset_mock()
                self.client.put_object.side_effect = error
                with self.assertRaises(type(error)) as caught:
                    self.storage.cas(probe.REF, None, b"new")
                self.assertIs(caught.exception, error)
                self.assertEqual(self.client.put_object.call_count, attempts)
                self.assertEqual(self.sleep.call_count, attempts - 1)

    def test_timeout_after_acceptance_requires_explicit_reconciliation(self):
        def publish(**request):
            self.client.get_object.return_value = {
                "Body": io.BytesIO(request["Body"]),
                "ContentLength": 3,
                "ETag": '"new"',
            }
            raise TimeoutError("private")

        self.client.put_object.side_effect = publish
        with self.assertRaises(TimeoutError):
            self.storage.cas(probe.REF, '"old"', b"new")
        self.client.put_object.assert_called_once()
        self.client.get_object.assert_not_called()
        self.sleep.assert_not_called()
        self.assertEqual(self.storage.read_ref(probe.REF), (b"new", '"new"'))

    def test_immutable_collision_requires_identical_bytes(self):
        for payload in (b"same", b"else"):
            with self.subTest(payload=payload):
                self.client.reset_mock()
                self.client.put_object.side_effect = [self.throttle, self.race, self.stale]
                self.client.get_object.return_value = {
                    "Body": io.BytesIO(payload),
                    "ContentLength": len(payload),
                    "ETag": '"opaque"',
                }
                if payload == b"same":
                    self.storage.put("packs/data", b"same")
                else:
                    with self.assertRaises(OSError):
                        self.storage.put("packs/data", b"same")
                request = call(
                    Bucket=lab.BUCKET, Key=f"{lab.PREFIX}/packs/data", Body=b"same", IfNoneMatch="*"
                )
                self.assertEqual(self.client.put_object.call_args_list, [request] * 3)
                self.client.get_object.assert_called_once()

    def test_unsafe_validators_never_reach_the_wire(self):
        for tag in ("", " * ", '"old","other"', 'W/"weak"', "bad\r\nheader"):
            with self.assertRaises(ValueError):
                self.storage.cas(probe.REF, tag, b"new")
        self.client.put_object.assert_not_called()

    def test_winning_etag_must_be_reusable(self):
        self.client.put_object.return_value = {"ETag": "*"}
        with self.assertRaises(ValueError):
            self.storage.cas(probe.REF, '"old"', b"new")
        self.client.put_object.assert_called_once()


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
        if create and path.endswith("/refs/main"):
            self.creates += 1
            if self.mode == "duplicate" and self.creates > 1:
                return reply("200 OK")
            if self.mode == "throttle" and self.creates == 2:
                return reply("429 Too Many Requests", b"<Error><Code>SlowDown</Code></Error>")
            if self.mode == "lost-ack":

                def lose_ack(status, headers, exc_info=None):
                    self.assertEqual(status.split()[0], "200")
                    return start("503 Service Unavailable", [("Content-Length", "0")], exc_info)

                return self.emulator(env, lose_ack)
        if self.mode == "lost-ack" and "prefix" in query and self.creates:
            return reply("403 Forbidden")
        if self.mode == "lost-inventory" and "prefix" in query and self.updates:
            return reply("503 Service Unavailable")
        if match:
            # Both clients must reach the wire with the same ETag. Let Moto
            # evaluate conditions individually as in tests/gateway_s3.py.
            if attempt <= 2:
                self.gate.wait(timeout=5)
                if self.mode == "two-winners":
                    return reply("200 OK")
                if self.mode == "aws-conflict" and attempt == 2:
                    return reply(
                        "409 Conflict", b"<Error><Code>ConditionalRequestConflict</Code></Error>"
                    )
            if self.mode == "throttle" and attempt in (2, 4):
                return reply("429 Too Many Requests")
            if self.mode == "accept-after-throttle" and attempt == 3:
                return reply("429 Too Many Requests")
            if self.mode == "permanent" and attempt >= 3:
                return reply("429 Too Many Requests")
            if self.mode in ("stale", "accept-after-throttle") and attempt > 2:
                return reply("200 OK")
            with self.meter.serialize:
                return self.emulator(env, start)
        return self.emulator(env, start)

    def exercise(self, mode=""):
        self.mode, self.calls, self.updates = mode, [], 0
        self.creates = 0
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
        compatible = mode in ("", "throttle", "aws-conflict")
        self.assertEqual(result.returncode, int(not compatible), result.stdout)
        report = json.loads(result.stdout)
        self.assertEqual(report["ok"], compatible)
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

    def test_throttling_needs_real_duplicate_loser_and_stale_responses(self):
        report = self.exercise("throttle")
        puts = report["put_http"]
        self.assertEqual(puts["duplicate"], [429, 412])
        self.assertCountEqual([puts["candidate_1"], puts["candidate_2"]], [[200], [429, 412]])
        self.assertEqual(puts["stale"], [429, 412])
        self.assertEqual(report["winners"], 1)
        updates = [match for _, _, _, match, _ in self.calls if match]
        self.assertEqual(len(updates), 5)
        self.assertEqual(len(set(updates)), 1)

    def test_aws_race_allows_409_but_stale_still_requires_412(self):
        report = self.exercise("aws-conflict")
        self.assertEqual(report["loser_http"], 409)
        self.assertEqual(report["stale_http"], 412)
        self.assertEqual(self.updates, 3)

    def test_throttle_cannot_hide_broken_or_missing_preconditions(self):
        report = self.exercise("permanent")
        self.assertEqual(report["step"], "stale_update")
        self.assertEqual(report["put_http"]["stale"], [429] * 3)
        self.assertEqual((report["error"], report["error_http"]), ("throttled", 429))
        self.assertNotIn("stale_http", report)
        report = self.exercise("accept-after-throttle")
        self.assertEqual(report["step"], "stale_update")
        self.assertEqual(report["put_http"]["stale"], [429, 200])
        self.assertEqual(report["stale_http"], 200)

    def test_lost_ack_is_never_replayed_or_masked_by_inventory(self):
        report = self.exercise("lost-ack")
        self.assertEqual(self.creates, 1)
        self.assertEqual(report["step"], "create_ref")
        self.assertEqual(report["ref_readback"], "base")
        self.assertEqual(report["put_http"]["create"], [503])
        self.assertEqual(report["error_http"], 503)
        self.assertEqual(report["inventory_error_http"], 403)
        self.assertIsNone(report["objects_left"])

    def test_sdk_timeout_after_throttle_is_not_a_conflict(self):
        from botocore.exceptions import ReadTimeoutError

        self.mode, self.calls, self.creates = "throttle", [], 0
        out, err = io.StringIO(), io.StringIO()
        with contextlib.closing(probe.client()) as client:
            # The first duplicate is throttled. Lose the second response
            # after the request reaches the emulator but before SDK parsing.
            session = client._endpoint.http_session
            send = session.send

            def lose_response(request):
                response = send(request)
                if request.method == "PUT" and self.creates == 3:
                    response.raw.close()
                    raise ReadTimeoutError(endpoint_url="private")
                return response

            with (
                patch.object(session, "send", lose_response),
                patch.object(probe, "client", return_value=client),
                patch.object(store, "sleep"),
                contextlib.redirect_stdout(out),
                contextlib.redirect_stderr(err),
            ):
                self.assertEqual(probe.main(OPTIONS), 1)
        report = json.loads(out.getvalue())
        self.assertNotIn("private", out.getvalue() + err.getvalue())
        self.assertEqual((report["step"], report["error"]), ("duplicate_create", "timeout"))
        self.assertEqual(report["put_http"]["duplicate"], [429])
        self.assertNotIn("error_http", report)
        self.assertEqual(report["ref_readback"], "base")
        self.assertEqual(self.creates, 3)

    def test_aws_and_r2_signed_requests_offline(self):
        from botocore.httpsession import URLLib3Session

        # Trap every SDK request before transport, including accidental retries.
        for endpoint, region in (
            ("https://s3.us-west-2.amazonaws.com", "us-west-2"),
            ("https://fixture.r2.cloudflarestorage.com", "auto"),
            ("https://fixture.eu.r2.cloudflarestorage.com", "auto"),
        ):
            with (
                self.subTest(region=region, endpoint=endpoint),
                patch.dict(
                    os.environ,
                    AWS_ENDPOINT_URL_S3=endpoint,
                    AWS_DEFAULT_REGION="us-west-2",
                    AWS_MAX_ATTEMPTS="7",
                ),
                patch.object(URLLib3Session, "send", side_effect=TimeoutError()) as send,
                contextlib.closing(probe.client()) as sdk,
            ):
                adapter = store.S3Store(lab.BUCKET)
                for writer in (adapter, store.S3Store(lab.BUCKET, client=sdk)):
                    send.reset_mock()
                    with self.assertRaises(TimeoutError):
                        writer.cas(probe.REF, '"old"', b"new")
                    send.assert_called_once()
                    request = send.call_args.args[0]
                    self.assertEqual(request.headers["If-Match"], b'"old"')
                    scope = f"/{region}/s3/aws4_request".encode()
                    self.assertTrue(scope in request.headers["Authorization"])
                    if region == "auto":
                        self.assertEqual(request.url, f"{endpoint}/{lab.BUCKET}/{probe.REF}")
                        self.assertEqual(int(request.headers["Content-Length"]), 3)
                        self.assertNotIn("Content-Encoding", request.headers)
                        self.assertEqual(
                            request.headers["X-Amz-Content-SHA256"],
                            hashlib.sha256(b"new").hexdigest().encode(),
                        )
                    else:
                        self.assertEqual(
                            writer.client.meta.config.request_checksum_calculation, "when_supported"
                        )

    def test_injected_client_cannot_replay_conditional_writes(self):
        with self.assertRaisesRegex(ValueError, "total_max_attempts"):
            store.S3Store(lab.BUCKET, client=self.client).cas(probe.REF, None, b"new")


if __name__ == "__main__":
    unittest.main()
