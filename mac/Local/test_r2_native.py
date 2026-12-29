"""Exercise Blood's direct R2 socket with synthetic frames and loopback Moto."""

import contextlib
import errno
import io
import os
import socket
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock, patch

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path[:0] = [str(HERE), str(ROOT), str(ROOT / "tests")]

import gateway_s3 as lab
import r2_native
from r2_meter import R2Meter

from bridges.mount import REQUEST, Engine, Snapshot, _Stream
from reference.driftfs import store as storage
from reference.driftfs.repo import Repo

BINARY = os.getenv("DRIFT_BIN")
PRIVATE = "synthetic-private-credential"
BASE = "a" * 64
TIP = "b" * 64
KEY = f"packs/aa/{BASE}"


def reply(status, data=b""):
    return struct.pack("<BI", status, len(data)) + data


def exchange(request, uri=lab.STORE):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as peer:
        peer.settimeout(15)
        peer.connect(os.environ["ASTRA_R2_SOCKET"])
        peer.sendall(uri.encode("ascii") + b"\n")
        if peer.recv(1) != b"+":
            raise ConnectionError("workspace rejected")
        peer.sendall(request)
        try:
            peer.shutdown(socket.SHUT_WR)
        except OSError as exc:
            # Darwin can report ENOTCONN after the server rejects a frame.
            if exc.errno != errno.ENOTCONN:
                raise
        with peer.makefile("rb") as responses:
            return responses.read()


class Relay(unittest.TestCase):
    def setUp(self):
        self.client = Mock()
        self.store = storage.S3Store(lab.BUCKET, lab.PREFIX, client=self.client)

    def test_private_socket_environment_shutdown_and_reuse(self):
        with patch.dict(os.environ, AWS_SECRET_ACCESS_KEY=PRIVATE, PYTHONPATH=PRIVATE):
            for _ in range(2):
                with r2_native.transport(self.store):
                    address = Path(os.environ["ASTRA_R2_SOCKET"])
                    self.assertEqual(stat.S_IMODE(address.parent.stat().st_mode), 0o700)
                    self.assertEqual(stat.S_IMODE(address.stat().st_mode), 0o600)
                    self.assertTrue(address.is_socket())
                    self.assertEqual(set(os.environ), {"PATH", "ASTRA_R2_SOCKET"})
                    self.assertEqual(Path(os.environ["PATH"]), address.parent)
                    self.assertEqual(list(address.parent.iterdir()), [address])
                    with self.assertRaises(RuntimeError), r2_native.transport(self.store):
                        self.fail("overlapping environments")
                    idle = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                    self.addCleanup(idle.close)
                    idle.settimeout(2)
                    idle.connect(str(address))
                    idle.sendall(lab.STORE.encode() + b"\n")
                    self.assertEqual(idle.recv(1), b"+")
                self.assertEqual(idle.recv(1), b"")
                self.assertFalse(address.parent.exists())
                self.assertEqual(os.environ["AWS_SECRET_ACCESS_KEY"], PRIVATE)
                self.assertEqual(os.environ["PYTHONPATH"], PRIVATE)

    def test_reject_other_workspaces_and_unrelated_objects(self):
        with (
            self.assertRaises(ValueError),
            r2_native.transport(storage.S3Store(lab.BUCKET, client=self.client)),
        ):
            self.fail("bucket root accepted")
        with r2_native.transport(self.store):
            for uri in ("s3://other/isolated", lab.STORE + "-other", lab.STORE + "/"):
                with self.assertRaisesRegex(ConnectionError, "workspace rejected"):
                    exchange(b"get\trefs/main\t\t\t0\n", uri)
            for frame in (
                b"get\t../refs/main\t\t\t0\n",
                b"get\tother\t\t\t0\n",
                b"put\trefs/main\t\t\t3\nbad",
                f"put\tpacks/bb/{BASE}\t\t\t3\nbad\n".encode(),
                f"cas\t{KEY}\t\t{TIP}\t0\n".encode(),
                b"inventory\t../other\t\t\t0\n",
                b"list\trefs/other\t\t\t0\n",
            ):
                self.assertFalse(exchange(frame))
        self.assertFalse(self.client.mock_calls)

    def test_readers_can_queue_before_first_accept(self):
        # Pause accepts entirely to make a burst reproducible across platforms.
        with contextlib.ExitStack() as stack:
            parent = tempfile.gettempdir()
            directory = stack.enter_context(
                tempfile.TemporaryDirectory(
                    dir=parent if len(os.fsencode(parent)) <= 76 else "/tmp"
                )
            )
            address = directory + "/r2.sock"
            stack.enter_context(r2_native._Server(address, self.store))
            for _ in range(16):
                peer = stack.enter_context(socket.socket(socket.AF_UNIX, socket.SOCK_STREAM))
                peer.settimeout(1)
                peer.connect(address)

    def test_socket_tuning_is_optional(self):
        self.client.get_object.side_effect = storage.Missing("unavailable")
        with (
            r2_native.transport(self.store),
            patch.object(socket.socket, "getsockopt", side_effect=OSError("unsupported")),
        ):
            self.assertEqual(exchange(b"get\trefs/main\t\t\t0\n"), reply(4))

    def test_truncated_request_never_reaches_sdk_and_shutdown_restores_environment(self):
        with (
            patch.dict(os.environ, AWS_SESSION_TOKEN=PRIVATE),
            self.assertRaisesRegex(RuntimeError, "interrupted"),
            r2_native.transport(self.store),
        ):
            directory = Path(os.environ["ASTRA_R2_SOCKET"]).parent
            self.assertFalse(exchange(f"put\t{KEY}\t\t\t64\nincomplete".encode()))
            raise RuntimeError("interrupted")
        self.assertFalse(directory.exists())
        self.assertFalse(self.client.mock_calls)
        self.assertNotIn("ASTRA_R2_SOCKET", os.environ)

    def test_binary_framing_concurrent_reads_and_sdk_error_identity(self):
        payload = bytes(range(256)) * 1024

        def get(**params):
            if params["Key"].endswith("/refs/main"):
                raise storage.Missing("unavailable")
            return {"Body": io.BytesIO(payload), "ContentLength": len(payload), "ETag": '"opaque"'}

        self.client.get_object.side_effect = get
        request = f"get\trefs/main\t\t\t0\nget\t{KEY}\t\t\t0\n".encode()
        with r2_native.transport(self.store), ThreadPoolExecutor(max_workers=3) as pool:
            for result in pool.map(exchange, [request] * 3):
                self.assertTrue(result == reply(4) + reply(0, payload))
        for observed in self.client.get_object.call_args_list:
            self.assertEqual(observed.kwargs["Bucket"], lab.BUCKET)
            self.assertIn(
                observed.kwargs["Key"], [lab.PREFIX + "/" + k for k in (KEY, "refs/main")]
            )

    def test_conditional_ref_retries_preserve_etag_and_suppress_diagnostics(self):
        def failure(status, code):
            error = RuntimeError(PRIVATE)
            error.response = {
                "ResponseMetadata": {"HTTPStatusCode": status},
                "Error": {"Code": code},
            }
            return error

        def ref(**_):
            return {"Body": io.BytesIO(BASE.encode()), "ContentLength": 64, "ETag": '"original"'}

        self.client.get_object.side_effect = ref
        self.client.put_object.side_effect = [
            failure(429, "SlowDown"),
            failure(412, "PreconditionFailed"),
            TimeoutError(PRIVATE),
        ]
        update = f"cas\trefs/main\t{BASE}\t{TIP}\t0\n".encode()
        with r2_native.transport(self.store), patch.object(storage, "sleep") as delay:
            result = exchange(update * 2)
        self.assertEqual(result, reply(3) + reply(9))
        delay.assert_called_once()
        self.assertEqual(self.client.get_object.call_count, 2)
        writes = self.client.put_object.call_args_list
        self.assertEqual(len(writes), 3)
        self.assertEqual(writes, [writes[0]] * 3)
        self.assertEqual(writes[0].kwargs["IfMatch"], '"original"')

    @unittest.skipUnless(BINARY, "requires a native Blood engine")
    def test_native_always_uses_private_socket_without_a_worker(self):
        binary = Path(BINARY).resolve(strict=True)
        self.client.get_object.return_value = {
            "Body": io.BytesIO(BASE.encode()),
            "ContentLength": len(BASE),
            "ETag": '"opaque"',
        }
        with (
            patch.dict(os.environ, AWS_SESSION_TOKEN=PRIVATE, DRIFT_S3_BRIDGE=PRIVATE),
            r2_native.transport(self.store),
        ):
            self.assertNotIn("DRIFT_S3_BRIDGE", os.environ)
            self.assertFalse((Path(os.environ["PATH"]) / "python3").exists())
            result = subprocess.run(
                [binary, "--store", lab.STORE, "head", "main"],
                capture_output=True,
                timeout=15,
                check=False,
            )
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout, BASE.encode() + b"\n")
        self.assertFalse(result.stderr)
        self.client.get_object.assert_called_once_with(
            Bucket=lab.BUCKET, Key=lab.PREFIX + "/refs/main"
        )

    @unittest.skipUnless(BINARY, "requires a native Blood engine")
    def test_native_idle_reader_loses_socket_without_retry_or_sigpipe(self):
        from bench_r2_native import BUCKET, PREFIX, fixture

        with tempfile.TemporaryDirectory() as tmp:
            sdk, pin, _ = fixture(Path(tmp))
        engine = Engine(BINARY, f"s3://{BUCKET}/{PREFIX}")
        with tempfile.TemporaryFile() as log:
            engine.reader_stderr = log
            with r2_native.transport(storage.S3Store(BUCKET, PREFIX, client=sdk)):
                stream = _Stream(engine, pin, False, False, 15)
                self.addCleanup(stream.abort)
            # The parent is absent before Blood starts its next socket write.
            child = stream.process
            child.stdin.write(REQUEST.pack(stream.rows["asset"], 0, 4096))
            self.assertEqual(child.wait(timeout=15), 1)
            self.assertFalse(child.stdout.read(1))
            with self.assertRaisesRegex(OSError, "exited with status 1"):
                stream.close()
            log.seek(0)
            self.assertIn(b"S3 transport error", log.read())
        self.assertEqual(sdk.gets, 0)

    @unittest.skipUnless(BINARY, "requires a native Blood engine")
    def test_native_ranges_batch_only_confirmed_frames_across_patch_locators(self):
        from bench_r2_native import BUCKET, PREFIX, MemorySDK
        from bench_reader import FRAME, fixture

        with tempfile.TemporaryDirectory() as tmp:
            pin, values, start = fixture(Path(tmp))
            sdk = MemorySDK(Path(tmp) / "store")

        engine = Engine(BINARY, f"s3://{BUCKET}/{PREFIX}")
        with r2_native.transport(storage.S3Store(BUCKET, PREFIX, client=sdk)):
            for path in ("original", "patched", "split"):
                with self.subTest(path=path), contextlib.closing(Snapshot(engine, pin)) as view:
                    sdk.gets = sdk.size = 0
                    pos = start + 100 * FRAME
                    size = 12 * FRAME
                    for _ in range(2):  # Cold, then warm with no additional traffic.
                        self.assertTrue(
                            view.read(path, pos, size) == values[path][pos : pos + size]
                        )
                        self.assertEqual((sdk.gets, sdk.size), (2, size))

            with contextlib.closing(Snapshot(engine, pin)) as view:
                sdk.gets = sdk.size = 0
                pos = start + 11 * FRAME + 7
                self.assertEqual(view.read("split", pos, 1), values["split"][pos : pos + 1])
                self.assertEqual((sdk.gets, sdk.size), (1, FRAME))
                # The hot frame and the patch pack at frames 12–13 leave
                # three cold runs. Both layouts share the same verified bytes.
                pos = start + 8 * FRAME + 3
                size = 8 * FRAME - 4
                for path in ("split", "patched"):
                    self.assertTrue(view.read(path, pos, size) == values[path][pos : pos + size])
                    self.assertEqual((sdk.gets, sdk.size), (4, 8 * FRAME))

    @unittest.skipUnless(BINARY, "requires a native Blood engine")
    def test_native_reader_integrity_recovery_and_transport_failure(self):
        from bench_r2_native import BUCKET, PREFIX, fixture

        with tempfile.TemporaryDirectory() as tmp:
            sdk, pin, expected = fixture(Path(tmp))

        get = sdk.get_object

        def corrupt_second_frame(**kwargs):
            response = get(**kwargs)
            data = bytearray(response["Body"].read())
            data[lab.FRAME] ^= 1
            response["Body"] = io.BytesIO(data)
            return response

        engine = Engine(BINARY, f"s3://{BUCKET}/{PREFIX}")
        store = storage.S3Store(BUCKET, PREFIX, client=sdk)
        with tempfile.TemporaryFile() as log, r2_native.transport(store):
            engine.reader_stderr = log
            with contextlib.closing(_Stream(engine, pin, False, False, 15)) as stream:
                with (
                    patch.object(sdk, "get_object", corrupt_second_frame),
                    self.assertRaisesRegex(OSError, "could not verify"),
                ):
                    stream.read("asset", 0, 1 << 20)
                self.assertEqual((sdk.gets, sdk.size), (1, 1 << 20))
                self.assertTrue(stream.read("asset", 0, 1 << 20) == expected[: 1 << 20])
                # Only the verified prefix of the failed batch was admitted.
                self.assertEqual((sdk.gets, sdk.size), (2, (2 << 20) - lab.FRAME))
                child = stream.process
                with (
                    patch.object(sdk, "get_object", side_effect=TimeoutError(PRIVATE)) as call,
                    self.assertRaisesRegex(OSError, "range reader failed"),
                ):
                    stream.read("asset", 2 << 20, 4096)
                call.assert_called_once()
                self.assertIsNone(stream.process)
                self.assertIsNotNone(child.returncode)
                self.assertTrue(child.stdin.closed and child.stdout.closed)
            log.seek(0)
            self.assertNotIn(PRIVATE.encode(), log.read())

    @unittest.skipUnless(BINARY, "requires a native Blood engine")
    def test_native_workspace_mismatch_and_lost_cas_reply(self):
        binary = Path(BINARY).resolve(strict=True)

        def fork(uri):
            return subprocess.run(
                [binary, "--store", uri, "fork", "main", "work"],
                capture_output=True,
                timeout=15,
                check=False,
            )

        def drop_ack(store, reader, writer, **kwargs):
            def write(data):
                if data == reply(0):
                    raise ConnectionResetError(PRIVATE)
                return writer.write(data)

            proxy = Mock(wraps=writer)
            proxy.write.side_effect = write
            serve(store, reader, proxy, **kwargs)

        self.client.get_object.return_value = {
            "Body": io.BytesIO(BASE.encode()),
            "ContentLength": 64,
            "ETag": '"original"',
        }
        self.client.put_object.return_value = {"ETag": '"new"'}
        serve = r2_native.s3_bridge.serve_existing
        with r2_native.transport(self.store):
            rejected = fork(lab.STORE + "-other")
            self.assertEqual(rejected.returncode, 1)
            self.assertFalse(self.client.mock_calls)
            with patch.object(r2_native.s3_bridge, "serve_existing", drop_ack):
                lost = fork(lab.STORE)
        self.assertEqual(lost.returncode, 1)
        self.assertFalse(lost.stdout)
        self.assertNotIn(PRIVATE.encode(), lost.stderr)
        self.assertIn(b"Check branch work before retrying", lost.stderr)
        self.client.put_object.assert_called_once_with(
            Bucket=lab.BUCKET, Key=lab.PREFIX + "/refs/work", IfNoneMatch="*", Body=BASE.encode()
        )


@unittest.skipUnless(BINARY and os.getenv("DRIFT_TEST_MOTO") == "1", "opt-in native loopback")
class Native(unittest.TestCase):
    def test_native_publication_and_metered_reads(self):
        binary = Path(BINARY).resolve(strict=True)
        with contextlib.ExitStack() as stack:
            temp = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve(strict=True)
            stack.enter_context(
                patch.dict(
                    os.environ,
                    clear=True,
                    PATH=os.defpath,
                    HOME=str(temp),
                    AWS_ACCESS_KEY_ID="synthetic",
                    AWS_SECRET_ACCESS_KEY=PRIVATE,
                    AWS_DEFAULT_REGION="us-east-1",
                    AWS_EC2_METADATA_DISABLED="true",
                    AWS_CONFIG_FILE=os.devnull,
                    AWS_SHARED_CREDENTIALS_FILE=os.devnull,
                    NO_PROXY="127.0.0.1",
                )
            )
            import boto3
            import botocore.session
            from botocore.config import Config

            stack.enter_context(patch.object(boto3, "DEFAULT_SESSION", None))
            wire, _, _ = stack.enter_context(lab.emulator())
            meter = R2Meter(lab.PREFIX)
            session = botocore.session.Session()
            meter.install(session)
            sdk = boto3.Session(botocore_session=session).client(
                "s3",
                endpoint_url=os.environ["AWS_ENDPOINT_URL_S3"],
                config=Config(retries={"total_max_attempts": 1}, proxies={}),
            )
            stack.callback(sdk.close)
            store = storage.S3Store(lab.BUCKET, lab.PREFIX, client=sdk)
            repo = Repo(store, workers=1)
            files = temp / "files"
            files.mkdir()
            data = bytes(range(256)) * 1024
            (files / "clip").write_bytes(data)
            wire.take()

            def run(*args, status=0):
                result = subprocess.run(
                    [binary, "--store", lab.STORE, *args],
                    cwd=temp,
                    capture_output=True,
                    check=False,
                    timeout=30,
                )
                self.assertNotIn(PRIVATE.encode(), result.stdout + result.stderr)
                self.assertEqual(result.returncode, status, result.stderr)
                return result.stdout

            with r2_native.transport(store):
                base = run("push", files).strip().decode()
                self.assertEqual(repo.head("main")[0], base)
                prior = meter.snapshot()
                self.assertEqual(
                    run("cat", "main", "clip", "--offset", "131070", "--length", "8"),
                    data[131070:131078],
                )
                after = meter.snapshot()
                for name in ("pack_bytes", "metadata_bytes", "range_requests"):
                    self.assertGreater(after[name], prior[name])
                run("fork", base, "work")
                run("fork", base, "work", status=3)
                edit = temp / "edit"
                edit.write_bytes(b"changed")
                # This is the gateway's pinned reader. Its idle socket must
                # coexist with another connection publishing the next head.
                with contextlib.closing(
                    Snapshot(Engine(binary, lab.STORE), "work", timeout=15)
                ) as pinned:
                    self.assertEqual(pinned.id, base)
                    updated = (
                        run("replace", "clip", edit, "--base", base, "-b", "work").strip().decode()
                    )
                    self.assertEqual(pinned.read("clip", 12, 9), data[12:21])
                self.assertEqual(repo.snapshot("work").id, updated)
                self.assertEqual(repo.snapshot(updated).read("clip"), b"changed")
                run("verify", updated)
            puts = [
                item for item in wire.take() if item.key == "refs/work" and item.method == "PUT"
            ]
            self.assertEqual([item.status for item in puts], [200, 412, 200])
            self.assertTrue(puts[-1].match)

            # Hold each pack at the HTTP boundary until all four SDK
            # requests have arrived. A serialized client cannot pass.
            from bench_r2_upload import fixture

            source = fixture(temp, 4)
            barrier = threading.Barrier(4, timeout=10)
            app = wire.app

            def rendezvous(env, start):
                if env["REQUEST_METHOD"] == "PUT" and "/packs/" in env["PATH_INFO"]:
                    barrier.wait()
                return app(env, start)

            with r2_native.transport(store, pack_puts=4), patch.object(wire, "app", rendezvous):
                pin = run("import", source, "asset", "--base", updated, "-b", "work").strip()
            writes = [call for call in wire.take() if call.method == "PUT"]
            self.assertEqual([call.key.split("/")[0] for call in writes[:4]], ["packs"] * 4)
            self.assertEqual(
                [call.key for call in writes if call.key.startswith("refs/")], ["refs/work"]
            )
            self.assertTrue(writes[-1].match)
            with r2_native.transport(store):
                run("verify", pin)
            wire.take()

            # The standalone CLI still uses an SDK worker. Even a working
            # ambient bridge must never rescue a rejected scoped connection.
            with patch.dict(
                os.environ,
                PATH=str(Path(sys.executable).parent),
                DRIFT_S3_BRIDGE=str(ROOT / "store/s3_bridge.py"),
                ASTRA_R2_PACK_PUTS="invalid-outside-direct-mode",
            ):
                self.assertEqual(run("head", "main").strip().decode(), base)
                self.assertEqual([c.key for c in wire.take()], ["refs/main"])
                for path in ("", PRIVATE, str(temp / PRIVATE)):
                    with patch.dict(os.environ, ASTRA_R2_SOCKET=path):
                        self.assertFalse(run("head", "main", status=1))
                self.assertFalse(wire.take())


if __name__ == "__main__":
    unittest.main()
