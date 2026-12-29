"""Run DRIFT_TEST_MOTO=1 python3 -IB mac/Local/test_r2.py in a Moto-enabled venv."""

from __future__ import annotations

import contextlib
import http.client
import io
import json
import os
import select
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parents[1] / "tests"))

import gateway_s3
import r2
from r2_meter import R2Meter

CONFIG = {
    "endpoint": "https://" + "a" * 32 + ".r2.cloudflarestorage.com",
    "bucket": gateway_s3.BUCKET,
    "prefix": "work/astra",
    "accessKeyId": "fake-r2-s3-key-for-test",
    "secretAccessKey": "fake-r2-secret-for-test",
    "sessionToken": "fake-r2-session-for-test",
    "initialize": False,
}

# This test-only launcher imports the packaged child, then permits only the
# loopback emulator. There is no environment variable or app flag for this.
BOOTSTRAP = r"""
import re, sys
sys.path.insert(0, sys.argv.pop(1))
import r2
r2.ENDPOINT = re.compile(r"http://127\.0\.0\.1:[0-9]+")
sys.exit(r2.main())
"""


# Exercise the packaged Sync opt-in with an in-memory token, independent of Swift.
FIRST_PULL = """
import contextlib
import sys
sys.path.insert(0, sys.argv[1])
from scripts import astra, astra_sync as sync
args = sync.arguments(["working", "--state-dir", "ledger", "--subtree", "notes"])
with contextlib.closing(astra.Gateway.session(sys.argv[2], sys.stdin.read().strip())) as api:
    with sync.workspace(args, "personal-v1", pipe_token=True) as folder:
        sync.Sync(args, folder, batch_small=True).once(api)
"""


def line(value):
    return (json.dumps(value) + "\n").encode()


class Protocol(unittest.TestCase):
    def test_older_or_unavailable_reader_keeps_batching_off(self):
        with patch.object(subprocess, "check_output") as help_text:
            self.assertFalse(r2.supports_small_batches(None))
            help_text.assert_not_called()
            help_text.return_value = b"  serve REV [--prefetch-packs]\n"
            self.assertFalse(r2.supports_small_batches("drift"))
            help_text.side_effect = subprocess.TimeoutExpired("drift", 3)
            self.assertFalse(r2.supports_small_batches("drift"))

    def test_count_consumed_body_bytes_not_headers_or_unread_remainder(self):
        meter = R2Meter("test/packs/project")
        for _ in range(2):
            context = {}
            meter.classify({"Key": "test/packs/project/packs/aa/key"}, context)
            parsed = {"Body": io.BytesIO(b"0123456789"), "ContentLength": 10}
            meter.opened(SimpleNamespace(status_code=206), parsed, context)
            stream = parsed["Body"]
            self.assertEqual(stream.read(2), b"01")
            self.assertEqual(stream.readinto(bytearray(3)), 3)
            stream.close()
        meter.opened(SimpleNamespace(status_code=403), {}, {})
        counts = meter.snapshot()
        self.assertEqual(counts["pack_bytes"], 10)
        self.assertEqual(counts["range_requests"], 2)
        self.assertEqual(counts["get_requests"], 2)
        self.assertEqual(counts["metadata_bytes"], 0)
        self.assertEqual(counts["received_bytes"], 10)

    def test_read_reports_coalesce_and_never_block_the_gateway(self):
        meter = R2Meter("private-prefix")
        cache = SimpleNamespace(hits=3)
        read, write = os.pipe()
        with os.fdopen(write, "wb", buffering=0) as writer, os.fdopen(read, "rb", buffering=0) as reader:
            report = meter.reporter(writer.fileno(), cache)
            self.assertFalse(os.get_blocking(write))
            os.set_blocking(read, False)
            with patch("r2_meter.time.monotonic", return_value=0) as clock:
                report()
                self.assertEqual(json.loads(reader.read()), meter.snapshot(3))
                clock.return_value = 2
                report()
                self.assertIsNone(reader.read())  # Unchanged.
                meter.received("pack_bytes", 1024)
                meter.listed(SimpleNamespace(status_code=200, content=b"xml"))
                report()
                self.assertIsNone(reader.read())  # Still within the interval.
                with self.assertRaises(BlockingIOError):
                    while True:
                        os.write(write, bytes(select.PIPE_BUF))
                clock.return_value = 4
                report()  # No room. The next update must retry the cumulative total.
                self.assertFalse(reader.read().strip(bytes(1)))  # No partial status line.
                clock.return_value = 6
                report()
                record = json.loads(reader.read())
                self.assertEqual(record, meter.snapshot(3))
                self.assertEqual(record["received_bytes"], 1027)
                self.assertTrue(all(type(value) is int for value in record.values()))
                reader.close()
                meter.frame_hit()
                clock.return_value = 8
                report()  # A closed status pipe must not interrupt file service.

    def test_reject_untrusted_hosts_and_ambiguous_profiles(self):
        endpoint = CONFIG["endpoint"]
        for suffix in ("", ".eu", ".fedramp", ".us"):
            url = endpoint.replace(".r2.", suffix + ".r2.")
            self.assertEqual(r2.validate(dict(CONFIG, endpoint=url + "/"))["endpoint"], url)
        for field, invalid in {
            "endpoint": [
                "http://127.0.0.1:9000",
                "https://example.org",
                endpoint.replace("https:", "http:"),
                endpoint.replace("https://", "https://user@"),
                endpoint + ".evil.test",
                endpoint + ":443",
                endpoint + "/bucket",
                endpoint + "//",
                endpoint + "?key",
                endpoint + "#",
                endpoint + "\n",
            ],
            "bucket": ["ab", "-bucket", "a.b", "Project", "abc-", "a" * 64],
            "prefix": ["", "/a", "a/", "a//b", "a/../b", "a/.", "a/%2e", "a" * 513],
            "accessKeyId": ["", None, " ", "a\n"],
            "secretAccessKey": ["", "two parts"],
            "sessionToken": ["a\r\nb", False],
            "initialize": [0, 1, "false", None],
            "host": ["test"],
        }.items():
            for value in invalid:
                with self.subTest(field=field, value=value), self.assertRaises(r2.UserError):
                    r2.validate(dict(CONFIG, **{field: value}))

    def test_sanitized_single_line_never_reaches_network(self):
        with tempfile.TemporaryDirectory() as temp:
            home = Path(temp) / "never-created"
            for raw in (
                b"{}",
                b'{"endpoint":"leaked","endpoint":"no"}\n',
                b'{"secretAccessKey":"' + b"x" * 16384 + b'"}\n',
                line(dict(CONFIG, endpoint="http://127.0.0.1:8080")),
            ):
                result = subprocess.run(
                    [sys.executable, "-ISB", HERE / "r2.py", "--home", home],
                    input=raw,
                    timeout=10,
                    capture_output=True,
                    check=False,
                )
                self.assertEqual(result.returncode, 1)
                self.assertEqual(result.stderr, b"")
                self.assertEqual(len(result.stdout.splitlines()), 1)
                self.assertEqual(set(json.loads(result.stdout)), {"error"})
                self.assertNotIn(b"leaked", result.stdout)
                self.assertNotIn(CONFIG["secretAccessKey"].encode(), result.stdout)
                self.assertFalse(home.exists())


@unittest.skipUnless(
    os.environ.get("DRIFT_TEST_MOTO") == "1", "set DRIFT_TEST_MOTO=1 for packaged S3 tests"
)
class Packaged(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        bundle = tempfile.TemporaryDirectory()
        cls.addClassCleanup(bundle.cleanup)
        cls.package = Path(bundle.name).resolve() / "Astra FS.app/Contents/Resources/Workspace"
        subprocess.run(
            ["bash", HERE / "package.sh", cls.package, "--with-r2"], check=True, timeout=180
        )
        # Match mac/build.sh's final Workspace contents.
        for module in ("mount.py", "journal.py"):
            (cls.package / "reference/driftfs" / module).unlink(missing_ok=True)
        cls.engine = "reference"
        if os.environ.get("ASTRA_TEST_BLOOD"):
            source = Path(os.environ["ASTRA_TEST_BLOOD"]).resolve(strict=True)
            helpers = cls.package.parents[1] / "Helpers"
            helpers.mkdir()
            shutil.copyfile(source, helpers / "drift")
            (helpers / "drift").chmod(0o755)
            (cls.package / "blood-engine").write_bytes(b"drift\n")
            cls.engine = "blood"
        cls.command = [sys.executable, "-ISB", "-c", BOOTSTRAP, cls.package, "--home"]

    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.root = Path(root.name).resolve()
        self.home = self.root / "Library/Application Support/Astra FS/R2/profile"
        self.env = {
            "HOME": str(self.root),
            "PATH": os.environ["PATH"],
            "AWS_ACCESS_KEY_ID": "test",
            "AWS_SECRET_ACCESS_KEY": "test",
            "AWS_DEFAULT_REGION": "us-east-1",
            "AWS_EC2_METADATA_DISABLED": "true",
            "AWS_CONFIG_FILE": os.devnull,
            "AWS_SHARED_CREDENTIALS_FILE": os.devnull,
        }
        clean = patch.dict(os.environ, self.env, clear=True)
        clean.start()
        self.addCleanup(clean.stop)
        emulated = gateway_s3.emulator()
        self.meter, self.s3, _ = emulated.__enter__()
        self.addCleanup(emulated.__exit__, None, None, None)
        self.config = dict(
            CONFIG,
            endpoint=self.s3.meta.endpoint_url,
            prefix=f"{gateway_s3.PREFIX}/{self._testMethodName}",
        )
        self.env.update(
            AWS_ACCESS_KEY_ID="untrusted",
            AWS_SECRET_ACCESS_KEY="untrusted",
            AWS_SESSION_TOKEN="untrusted",
            AWS_PROFILE="untrusted",
            AWS_ENDPOINT_URL_S3="http://127.0.0.1:1",
            HTTP_PROXY="http://127.0.0.1:1",
        )
        self.meter.take()

    @contextlib.contextmanager
    def gateway(self, home=None, **changes):
        home = home or self.home
        access = home / "access"
        with subprocess.Popen(
            [*self.command, home],
            cwd=self.root,
            env=self.env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        ) as child:
            try:
                child.stdin.write(line(dict(self.config, **changes)))
                child.stdin.flush()
                self.assertTrue(select.select([child.stdout], [], [], 15)[0], "launch timed out")
                ready = json.loads(child.stdout.readline())
                self.assertEqual(set(ready), {"port"}, ready)
                port = ready["port"]
                self.assertEqual(int((access / "port").read_text()), port)
                for path in (access, home, home / "state"):
                    self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o700)
                for name in ("port", "agent.token", "viewer.token", "clients.json"):
                    self.assertEqual(stat.S_IMODE((access / name).stat().st_mode), 0o600)

                def cli(*args, name="agent", success=True):
                    env = dict(
                        self.env,
                        ASTRA_URL=f"http://127.0.0.1:{port}",
                        ASTRA_TOKEN_FILE=str(access / (name + ".token")),
                    )
                    result = subprocess.run(
                        [sys.executable, "-ISB", self.package / "scripts/astra.py", *args],
                        env=env,
                        cwd=self.root,
                        capture_output=True,
                        timeout=40,
                        check=False,
                    )
                    self.assertEqual(result.returncode == 0, success, result.stderr)
                    return result.stdout

                yield port, cli
                child.stdin.close()
                self.assertEqual(child.wait(timeout=10), 0)
                self.assertFalse((access / "port").exists())
                self.assertEqual(child.stdout.read(), b"")
                self.assertEqual(child.stderr.read(), b"")
            finally:
                if child.poll() is None:
                    child.kill()

    def attempt(self, request=None, *, success=False, home=None, **changes):
        payload = line(dict(self.config, **changes))
        command = [*self.command, home or self.home]
        if request is not None:
            command.append("--folder")
            payload += line(request)
        process = subprocess.run(
            command,
            cwd=self.root,
            env=self.env,
            input=payload,
            capture_output=True,
            timeout=40,
            check=False,
        )
        self.assertEqual(process.stderr, b"")
        self.assertEqual(process.returncode, 0 if success else 1, process.stdout)
        for key in ("accessKeyId", "secretAccessKey", "sessionToken"):
            self.assertNotIn(self.config[key].encode(), process.stdout)
        rows = [json.loads(row) for row in process.stdout.splitlines()]
        if request is None:
            self.assertEqual(len(rows), 1)
        for row in rows[:-1]:
            self.assertEqual(set(row), {"progress"})
            self.assertEqual(set(row["progress"]), {"phase", "files", "bytes"})
        field = "result" if success else "error"
        self.assertEqual(set(rows[-1]), {field}, rows)
        if success:
            self.assertGreater(len(rows), 1)
        return rows[-1][field]

    def test_restored_moto_branch_cannot_replace_newer_local_file(self):
        folder = self.root / "working"
        state = self.root / "working-state"
        with self.gateway(initialize=True) as (port, cli):
            env = dict(
                self.env,
                ASTRA_URL=f"http://127.0.0.1:{port}",
                ASTRA_TOKEN_FILE=str(self.home / "access/agent.token"),
            )

            def once(expected=0):
                result = subprocess.run(
                    [sys.executable, "-ISB", self.package / "scripts/astra_sync.py", str(folder),
                     "--once", "--subtree", "notes", "--state-dir", str(state)],
                    env=env, cwd=self.root, capture_output=True, timeout=40,
                )
                self.assertEqual(result.returncode, expected, result.stderr)
                return result

            once()
            (folder / "scene.txt").write_bytes(b"old")
            once()
            old = cli("head").decode().strip()
            (folder / "scene.txt").write_bytes(b"newer")
            once()
            self.assertNotEqual(cli("head").decode().strip(), old)
            self.s3.put_object(
                Bucket=self.config["bucket"],
                Key=self.config["prefix"] + "/refs/main",
                Body=old.encode("ascii"),
            )
            self.assertIn(b"branch history", once(expected=1).stderr)
            self.assertEqual((folder / "scene.txt").read_bytes(), b"newer")
            self.assertEqual(cli("head").decode().strip(), old)

    def test_packaged_first_pull_batches_only_with_blood(self):
        source = self.root / "source"
        source.mkdir()
        files = {f"note-{i:03}.txt": f"note {i}".encode() for i in range(64)}
        for name, data in files.items():
            (source / name).write_bytes(data)
        with self.gateway(initialize=True) as (port, cli):
            plan = dict(action="plan", branch="main", source=str(source), path="notes")
            review = self.attempt(plan, success=True)
            self.attempt(
                dict(plan, action="import", base=review["base"], manifest=review["manifest"]),
                success=True,
            )
            access = json.loads(cli("access"))
            if self.engine == "blood":
                self.assertIs(access.get("batch_small"), True)
            else:
                self.assertNotIn("batch_small", access)

            self.meter.take()
            subprocess.run(
                [sys.executable, "-ISB", "-c", FIRST_PULL, self.package, f"http://127.0.0.1:{port}"],
                input=(self.home / "access/agent.token").read_bytes(),
                env=self.env, cwd=self.root, check=True, timeout=30,
            )
            installed = {p.name: p.read_bytes() for p in (self.root / "working").iterdir()}
            self.assertEqual(installed, files)
            meter = json.loads(cli("meter"))
            if self.engine == "blood":
                self.assertEqual((meter["small_batches"], meter["small_files"]), (1, len(files)))
                self.assertEqual(meter["ranges"], 0)
                packs = [r for r in self.meter.take() if "/packs/" in r.key]
                self.assertEqual([(r.method, r.status) for r in packs], [("GET", 206)])
            else:
                self.assertNotIn("small_batches", meter)
                self.assertEqual(meter["ranges"], len(files))

    def test_temporary_credentials_two_agents_and_cold_range(self):
        app = self.meter.app
        observed = []

        def record(env, start):
            observed.append(
                (
                    "Credential=" + self.config["accessKeyId"] + "/"
                    in env.get("HTTP_AUTHORIZATION", ""),
                    env.get("HTTP_X_AMZ_SECURITY_TOKEN") == self.config["sessionToken"],
                )
            )
            return app(env, start)

        self.meter.app = record
        token = self.home / "access/agent.token"
        source = self.root / "movie.mp4"
        data = bytes(range(256)) * 32769
        source.write_bytes(data)
        with self.gateway(initialize=True) as (port, cli):
            first_token = token.read_bytes()
            self.assertIn("already open", self.attempt())
            with contextlib.closing(
                http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            ) as conn:
                conn.request("GET", "/v1/meter")
                self.assertEqual(conn.getresponse().status, 401)
            cli("push", source, "movie.mp4", name="viewer", success=False)
            cli("push", source, "movie.mp4")
            with self.gateway(self.root / "second") as (_, peer):
                pin = peer("head").decode().strip()
                before = json.loads(peer("meter", name="viewer"))
                self.assertEqual(before["engine"], self.engine)
                self.assertEqual(before["r2"]["pack_bytes"], 0)
                self.assertGreater(before["r2"]["metadata_bytes"], 0)
                self.assertEqual(
                    set(before["r2"]),
                    {
                        "received_bytes",
                        "pack_bytes",
                        "metadata_bytes",
                        "get_requests",
                        "pack_requests",
                        "metadata_requests",
                        "list_requests",
                        "range_requests",
                        "cache_hits",
                    },
                )
                self.meter.take()
                read = ("get", "movie.mp4", "--offset", "3222444", "--length", "71", "--ref", pin)
                self.assertEqual(peer(*read, name="viewer"), data[3222444:3222515])
                cold = json.loads(peer("meter"))
                events = self.meter.take()
                packs = [r for r in events if "/packs/" in r.key]
                self.assertTrue(packs)
                self.assertTrue(all(r.status == 206 and r.span for r in packs))
                self.assertEqual(cold["file_bytes"] - before["file_bytes"], 71)
                self.assertEqual(cold["r2"]["pack_bytes"], sum(r.size for r in packs))
                self.assertEqual(cold["r2"]["pack_bytes"], 128 << 10)
                self.assertEqual(cold["r2"]["pack_requests"], len(packs))
                self.assertEqual(cold["r2"]["range_requests"], len(packs))
                self.assertEqual(
                    cold["r2"]["received_bytes"] - before["r2"]["received_bytes"],
                    sum(r.size for r in events),
                )
                self.assertEqual(peer(*read), data[3222444:3222515])
                warm = json.loads(peer("meter"))
                self.assertEqual(self.meter.take(), [])
                self.assertEqual(warm["file_bytes"] - cold["file_bytes"], 71)
                self.assertEqual(warm["r2"]["received_bytes"], cold["r2"]["received_bytes"])
                self.assertGreater(warm["r2"]["cache_hits"], cold["r2"]["cache_hits"])
                peer("branches")
                peer("head")
                peer("head")
                refreshed = json.loads(peer("meter"))["r2"]
                metadata = self.meter.take()
                self.assertEqual(len(metadata), 3)
                self.assertEqual(
                    refreshed["metadata_bytes"] - warm["r2"]["metadata_bytes"],
                    sum(r.size for r in metadata),
                )
                self.assertEqual(
                    refreshed["metadata_requests"] - warm["r2"]["metadata_requests"], 3
                )
                self.assertEqual(refreshed["list_requests"], 1)
                source.write_bytes(b"new version")
                peer("push", source, "movie.mp4")
                self.assertEqual(cli("get", "movie.mp4"), b"new version")
        self.assertTrue(observed)
        self.assertEqual(set(observed), {(True, True)})
        with self.gateway(accessKeyId="rotated", secretAccessKey="rotated", sessionToken="") as (
            _,
            cli,
        ):
            self.assertEqual(cli("get", "movie.mp4"), b"new version")
            self.assertEqual(token.read_bytes(), first_token)
        for path in self.home.rglob("*"):
            if path.is_file():
                blob = path.read_bytes()
                for field in ("accessKeyId", "secretAccessKey", "sessionToken"):
                    self.assertNotIn(self.config[field].encode(), blob)
        self.assertFalse(list(self.package.rglob("*.pyc")))

    def test_initialization_requires_confirmed_empty_prefix(self):
        self.assertIn("main", self.attempt())
        key = self.config["prefix"] + "/unrelated.txt"
        self.s3.put_object(Bucket=self.config["bucket"], Key=key, Body=b"preserve")
        self.meter.take()
        self.assertIn("empty prefix", self.attempt(initialize=True))
        self.assertTrue(all(event.method == "GET" for event in self.meter.take()))
        self.assertEqual(
            self.s3.get_object(Bucket=self.config["bucket"], Key=key)["Body"].read(), b"preserve"
        )

    def test_denied_list_has_no_side_effect_or_diagnostics(self):
        def denied(_env, start):
            body = (
                b"<Error><Code>AccessDenied</Code><Message>"
                + CONFIG["secretAccessKey"].encode()
                + b"</Message></Error>"
            )
            start(
                "403 Forbidden",
                [("Content-Type", "application/xml"), ("Content-Length", str(len(body)))],
            )
            return [body]

        self.meter.app = denied
        self.assertIn("denied", self.attempt(initialize=True))
        self.assertEqual([e.method for e in self.meter.take()], ["GET"])
        self.assertEqual(list((self.home / "state").iterdir()), [])

    def test_lost_ref_ack_is_never_retried_as_another_write(self):
        app = self.meter.app
        attempts = []

        def drop_receipt(env, start):
            if env["REQUEST_METHOD"] != "PUT" or not env["PATH_INFO"].endswith("/refs/main"):
                return app(env, start)
            attempts.append(env.get("HTTP_IF_MATCH"))

            def lost(status, headers, exc_info=None):
                if status.startswith("200"):
                    return start("503 Service Unavailable", [("Content-Length", "0")], exc_info)
                return start(status, headers, exc_info)

            return app(env, lost)

        source = self.root / "assets"
        source.mkdir()
        (source / "model").write_bytes(b"preserve")
        with self.gateway(initialize=True) as (_, cli):
            plan = {"action": "plan", "branch": "main", "source": str(source), "path": "assets"}
            reviewed = self.attempt(plan, success=True)
            request = dict(
                plan, action="import", base=reviewed["base"], manifest=reviewed["manifest"]
            )
            self.meter.app = drop_receipt
            self.attempt(request)
            self.assertEqual(len(attempts), 1)
            self.assertTrue(attempts[0])
            self.assertEqual(cli("get", "assets/model"), b"preserve")
            self.assertIn("branch changed", self.attempt(request))
            self.assertEqual(len(attempts), 1)
            self.assertEqual((source / "model").read_bytes(), b"preserve")

    def interrupt_pack(self, request, method):
        app = self.meter.app
        entered, resume = threading.Event(), threading.Event()

        def pause(env, start):
            if env["REQUEST_METHOD"] == method and "/packs/" in env["PATH_INFO"]:
                entered.set()
                resume.wait(timeout=15)
            return app(env, start)

        self.meter.app = pause
        with subprocess.Popen(
            [*self.command, self.home, "--folder"],
            cwd=self.root,
            env=self.env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        ) as child:
            try:
                child.stdin.write(line(self.config) + line(request))
                child.stdin.flush()
                self.assertTrue(entered.wait(timeout=10))
                child.terminate()
                resume.set()
                out, err = child.communicate(timeout=15)
                self.assertEqual(child.returncode, 1)
                self.assertEqual(err, b"")
                self.assertIn("cancelled", json.loads(out.splitlines()[-1])["error"])
            finally:
                resume.set()
                self.meter.app = app
                if child.poll() is None:
                    child.kill()

    def test_cancel_before_folder_publication_then_retry(self):
        source = self.root / "scene"
        source.mkdir()
        (source / "asset").write_bytes(b"asset")
        with self.gateway(initialize=True) as (_, cli):
            plan = {"action": "plan", "branch": "main", "source": str(source), "path": "scene"}
            reviewed = self.attempt(plan, success=True)
            request = dict(
                plan, action="import", base=reviewed["base"], manifest=reviewed["manifest"]
            )
            self.interrupt_pack(request, "PUT")
            self.assertEqual(json.loads(cli("ls"))["commit"], reviewed["base"])
            saved = self.attempt(request, success=True)
            dest = self.root / "restore"
            restore = {
                "action": "restore",
                "path": "scene",
                "destination": str(dest),
                "revision": saved["commit"],
            }
            self.interrupt_pack(restore, "GET")
            self.assertFalse(dest.exists())
            self.assertFalse(list(self.root.glob(".astra-folder-*")))
            self.attempt(restore, success=True)
            self.assertEqual((dest / "asset").read_bytes(), b"asset")

    def test_missing_head_wrong_namespace_and_damaged_profile_fail_closed(self):
        with self.gateway(initialize=True):
            pass
        self.s3.delete_object(
            Bucket=self.config["bucket"], Key=self.config["prefix"] + "/refs/main"
        )
        self.meter.take()
        self.assertIn("main", self.attempt())
        self.assertIn("already connected", self.attempt(initialize=True))
        self.assertIn("another R2 workspace", self.attempt(prefix="other"))
        self.assertIn("another R2 workspace", self.attempt(bucket="other-bucket"))
        self.assertIn("another R2 workspace", self.attempt(endpoint="http://127.0.0.1:1"))
        self.assertEqual([e.method for e in self.meter.take()], ["GET"])
        (self.home / "access/viewer.token").write_text("corrupt")
        self.attempt()
        self.assertEqual(self.meter.take(), [])

    def test_folder_ingest_and_verified_restore_during_live_gateway(self):
        source = self.root / "node_modules"
        (source / ".bin").mkdir(parents=True)
        (source / "tool").mkdir()
        entry = source / "tool/index.js"
        entry.write_bytes(b"console.log(42)")
        entry.chmod(0o755)
        (source / ".bin/tool").symlink_to("../tool/index.js")
        path = "Projects/node_modules"
        plan = {"action": "plan", "branch": "main", "source": str(source), "path": path}
        self.attempt(plan, initialize=True)
        self.assertFalse(self.home.exists())
        with self.gateway(initialize=True) as (_, cli):
            before = json.loads(cli("meter"))["r2"]
            self.attempt(plan, initialize=True)
            for protected in (
                self.home / "access",
                self.home.parent / "other/access",
                self.home.parents[1] / "Local/access",
                self.root / ".astra-fs/Drive",
                self.root / "Library",
                self.root,
            ):
                self.assertIn("private", self.attempt(dict(plan, source=str(protected))))
            reviewed = self.attempt(plan, success=True)
            publication = dict(
                plan, action="import", base=reviewed["base"], manifest=reviewed["manifest"]
            )
            saved = self.attempt(publication, success=True)
            self.assertEqual(saved["files"], 1)
            self.assertEqual(saved["links"], 1)
            self.assertEqual(json.loads(cli("meter"))["r2"], before)
            self.assertEqual(cli("get", path + "/tool/index.js"), entry.read_bytes())
            revision = {"path": path, "revision": saved["commit"]}
            checked = self.attempt(
                dict(revision, action="verify", source=str(source)), success=True
            )
            self.assertEqual(checked["manifest"], reviewed["manifest"])
            dest = self.root / "restored"
            restore = dict(revision, action="restore", destination=str(dest))
            self.attempt(restore, success=True)
            self.attempt(restore)
            self.assertEqual((dest / "tool/index.js").read_bytes(), entry.read_bytes())
            self.assertEqual(stat.S_IMODE((dest / "tool/index.js").stat().st_mode), 0o755)
            self.assertEqual(os.readlink(dest / ".bin/tool"), "../tool/index.js")
            self.attempt(publication)
            self.assertTrue(entry.exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
