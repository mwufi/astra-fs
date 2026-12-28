"""Exercise the shipped Caddyfile with a test upstream and a real loopback gateway."""

import contextlib
import http.client
import io
import json
import os
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(ROOT))

from scripts import astra_auth, astra_gateway

HOST = "astra.internal.example"
ADDRESS = "127.0.0.1"
LIMIT = 8 * 1024 * 1024
URL = "/v1/files/private%20path?ref=private-test-ref"
AUTH = "Bearer synthetic-test-value"


class Upstream(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def respond(self, status, body, **headers):
        self.send_response(status)
        self.send_header("Cache-Control", "public, max-age=3600")
        for key, value in headers.items():
            self.send_header(key, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body[:1])
        if self.path == "/v1/stream":
            self.server.release.wait(timeout=5)
        self.wfile.write(body[1:])

    def do_GET(self):
        self.server.requests.append((self.path, self.headers))
        if self.headers.get("X-Test-Fail"):
            self.close_connection = True
            return
        if self.path == "/healthz":
            self.respond(200, b"ok")
        elif self.headers.get("Authorization") != AUTH:
            self.respond(401, b"")
        elif self.path == "/v1/stream":
            self.respond(200, b"ab")
        else:
            self.respond(
                206,
                b"\x00\xff",
                **{"Content-Range": "bytes 1-2/8", "ETag": '"revision"'},
            )

    def do_PUT(self):
        self.server.requests.append((self.path, self.headers))
        length = int(self.headers["Content-Length"])
        first = self.rfile.read(1)
        self.server.started.set()
        data = first + self.rfile.read(length - 1)
        self.respond(200, data)


class CaddyCase(unittest.TestCase):
    host = HOST

    @classmethod
    def setUpClass(cls):
        # Keep keys and mutable staging away from synchronized source trees.
        tmp = tempfile.TemporaryDirectory(prefix="astra-proxy-")
        cls.addClassCleanup(tmp.cleanup)
        work = cls.work = Path(tmp.name)
        cls.logs = work / "proxy.log"
        stack = contextlib.ExitStack()
        cls.addClassCleanup(stack.close)
        cls.upstream = stack.enter_context(cls.server())
        thread = threading.Thread(target=cls.upstream.serve_forever, args=(0.05,), daemon=True)
        thread.start()
        cls.addClassCleanup(thread.join, 5)
        cls.addClassCleanup(cls.upstream.shutdown)
        with socket.socket() as sock:
            sock.bind((ADDRESS, 0))
            cls.port = sock.getsockname()[1]
        config = (HERE / "Caddyfile").read_text().replace(HOST, cls.host)
        config = config.replace(":8443", f":{cls.port}").replace("/etc/astra-proxy/", "")
        config = config.replace(":8787", f":{cls.upstream.server_port}")
        (work / "Caddyfile").write_text(config)
        env = {"HOME": str(work), "PATH": os.environ["PATH"], "TMPDIR": str(work)}
        # An isolated disposable loopback certificate. Never access the host trust store.
        san = "IP" if cls.host == ADDRESS else "DNS"
        subprocess.run(
            [
                "openssl",
                "req",
                "-x509",
                "-newkey",
                "rsa:2048",
                "-nodes",
                "-days",
                "1",
                "-subj",
                f"/CN={cls.host}",
                "-addext",
                f"subjectAltName={san}:{cls.host}",
                "-keyout",
                "privkey.pem",
                "-out",
                "fullchain.pem",
            ],
            cwd=work,
            env=env,
            check=True,
            stderr=subprocess.PIPE,
        )
        cls.context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        cls.context.load_verify_locations(cafile=str(work / "fullchain.pem"))
        caddy = shutil.which("caddy")
        if not caddy:
            raise RuntimeError("test_proxy.py requires Caddy and OpenSSL on PATH")
        args = ["--config", "Caddyfile", "--adapter", "caddyfile"]
        subprocess.run([caddy, "validate", *args], cwd=work, env=env, check=True)
        with cls.logs.open("wb") as logs:
            cls.proxy = subprocess.Popen(
                [caddy, "run", *args],
                cwd=work,
                env=env,
                stdout=logs,
                stderr=subprocess.STDOUT,
            )
        cls.addClassCleanup(cls.stop_proxy)
        for _ in range(100):
            if cls.proxy.poll() is not None:
                raise RuntimeError(cls.logs.read_text())
            try:
                cls.connect().close()
                return
            except ConnectionRefusedError:
                time.sleep(0.05)
        raise TimeoutError("Caddy did not start")

    @classmethod
    def stop_proxy(cls):
        cls.proxy.terminate()
        try:
            cls.proxy.wait(timeout=5)
        except subprocess.TimeoutExpired:
            cls.proxy.kill()
            cls.proxy.wait()
        logs = cls.logs.read_text()
        for value in (
            AUTH,
            "synthetic-test-value",
            "private-test-ref",
            "private%20path",
            "astra_v1_",
            "private-shot",
        ):
            if value in logs:
                raise AssertionError("proxy emitted request metadata")

    @classmethod
    def connect(cls):
        conn = http.client.HTTPSConnection(cls.host, cls.port, context=cls.context)
        raw = socket.create_connection((ADDRESS, cls.port), timeout=3)
        conn.sock = cls.context.wrap_socket(raw, server_hostname=cls.host)
        return conn


class ProxyTest(CaddyCase):
    @classmethod
    def server(cls):
        upstream = ThreadingHTTPServer((ADDRESS, 0), Upstream)
        upstream.requests = []
        upstream.started = threading.Event()
        upstream.release = threading.Event()
        return upstream

    def request(self, method, path, status, **kwargs):
        conn = self.connect()
        self.addCleanup(conn.close)
        conn.request(method, path, **kwargs)
        reply = conn.getresponse()
        self.assertEqual(reply.status, status)
        self.assertEqual(reply.getheader("Cache-Control"), "private, no-store, no-transform")
        return reply, reply.read()

    def test_routes_and_auth(self):
        self.assertEqual(self.request("GET", "/healthz", 200)[1], b"ok")
        self.request("GET", URL, 401)
        count = len(self.upstream.requests)
        self.request("GET", "/debug", 404)
        self.request("POST", "/healthz", 404)
        self.assertEqual(len(self.upstream.requests), count)

    def test_range_and_etag(self):
        headers = {
            "Authorization": AUTH,
            "Range": "bytes=1-2",
            "Accept-Encoding": "gzip",
        }
        reply, data = self.request("GET", URL, 206, headers=headers)
        self.assertEqual(reply.getheader("Content-Range"), "bytes 1-2/8")
        self.assertEqual(reply.getheader("Content-Length"), "2")
        self.assertIsNone(reply.getheader("Transfer-Encoding"))
        self.assertEqual(reply.getheader("ETag"), '"revision"')
        self.assertEqual(data, b"\x00\xff")
        path, received = self.upstream.requests[-1]
        self.assertEqual(path, URL)
        self.assertEqual(received["Range"], headers["Range"])
        self.assertIsNone(received.get("Accept-Encoding"))

    def test_limit_and_preconditions(self):
        headers = {
            "Authorization": AUTH,
            "Content-Range": "bytes 0-8388607/8388608",
            "If-Match": '"base"',
        }
        data = bytes(range(256)) * (LIMIT // 256)
        self.assertEqual(self.request("PUT", URL, 200, headers=headers, body=data)[1], data)
        path, received = self.upstream.requests[-1]
        self.assertEqual(path, URL)
        for key, value in headers.items():
            self.assertEqual(received[key], value)
        count = len(self.upstream.requests)
        self.request(
            "PUT",
            URL,
            413,
            headers={"Content-Length": str(LIMIT + 1), "Expect": "100-continue"},
        )
        self.request("PUT", URL, 411, body=iter([b"chunked"]))
        self.assertEqual(len(self.upstream.requests), count)

    def test_streaming(self):
        self.upstream.started.clear()
        conn = self.connect()
        self.addCleanup(conn.close)
        conn.request(
            "PUT",
            URL,
            body=b"a",
            headers={"Content-Length": "2", "Authorization": AUTH},
        )
        self.assertTrue(self.upstream.started.wait(timeout=2), "proxy buffered the request")
        conn.send(b"b")
        self.assertEqual(conn.getresponse().read(), b"ab")

        conn = self.connect()
        self.addCleanup(conn.close)
        conn.request("GET", "/v1/stream", headers={"Authorization": AUTH})
        try:
            reply = conn.getresponse()
            self.assertEqual(reply.read(1), b"a")
        finally:
            self.upstream.release.set()
        self.assertEqual(reply.read(), b"b")

    def test_upstream_failure(self):
        self.request("GET", URL, 502, headers={"Authorization": AUTH, "X-Test-Fail": "yes"})


class GatewayTest(CaddyCase):
    # The actual client can verify an IP SAN without DNS or host configuration.
    host = ADDRESS

    @classmethod
    def auth(cls, action, *args):
        with contextlib.redirect_stdout(io.StringIO()):
            result = astra_auth.main([action, "--auth-file", str(cls.auth_file), *args])
        if result:
            raise RuntimeError(f"credential operation failed: {action}")

    @classmethod
    def server(cls):
        cls.auth_file = cls.work / "clients.json"
        cls.tokens = cls.work / "tokens"
        output = ["--output-dir", str(cls.tokens)]
        cls.auth("init", *output)
        grant = ["--name", "worker", "--branch", "shots", "--subtree", "renders", "--allow-fork"]
        cls.auth("add", *output, *grant)
        cls.auth("revoke", "--name", "agent")
        engine = ["--bin", os.environ["DRIFT_BIN"]] if os.getenv("DRIFT_BIN") else ["--reference"]
        paths = ["--store", str(cls.work / "store"), "--state", str(cls.work / "state")]
        options = [*engine, *paths, "--auth-file", str(cls.auth_file), "--init", "--port", "0"]
        return astra_gateway.serve(astra_gateway.options(options))

    def cli(self, actor, *args, error=None, trust=True):
        env = {
            "SSL_CERT_FILE": str(self.work / "fullchain.pem") if trust else os.devnull,
            "SSL_CERT_DIR": str(self.work),
            "ASTRA_URL": f"https://{self.host}:{self.port}",
            "ASTRA_TOKEN_FILE": str(self.tokens / (actor + ".token")),
            "ASTRA_BRANCH": "shots",
        }
        result = subprocess.run(
            [sys.executable, "-I", "-B", ROOT / "scripts/astra.py", *args],
            cwd=self.work,
            env=env,
            capture_output=True,
            check=False,
            timeout=90,
        )
        if b"astra_v1_" in result.stdout + result.stderr:
            self.fail("client emitted credentials")
        self.assertEqual(result.returncode, 1 if error else 0, result.stderr)
        if error:
            self.assertIn(error.encode(), result.stderr)
            self.assertEqual(result.stdout, b"")
        return result.stdout

    def test_publish_read_and_revoke_over_tls(self):
        self.cli("worker", "head", "main", trust=False, error="TLS certificate verification failed")
        base = self.cli("worker", "head", "main").decode().strip()
        self.cli("worker", "fork", "shots", "--base", base)
        path = "renders/private-shot + 1.mp4"
        source = self.work / "source"
        data = os.urandom(LIMIT + 4096)
        source.write_bytes(data)
        self.cli("worker", "push", source, "outside.mp4", "--base", base, error="HTTP 403")
        stages = self.upstream.staging
        with patch.object(stages, "append", wraps=stages.append) as append:
            pin = self.cli("worker", "push", source, path, "--base", base).decode().strip()
        blocks = [(call.args[2], len(call.args[3])) for call in append.call_args_list]
        self.assertEqual(blocks, [(0, LIMIT), (LIMIT, 4096)])
        self.cli("viewer", "push", source, path, "--base", pin, error="HTTP 403")
        span = ["--ref", pin, "--offset", str(LIMIT - 37), "--length", "101"]
        self.assertEqual(self.cli("viewer", "get", path, *span), data[LIMIT - 37 : LIMIT + 64])
        meter = json.loads(self.cli("viewer", "meter"))
        self.assertEqual(meter["upload_bytes"], len(data))
        self.assertEqual((meter["ranges"], meter["file_bytes"], meter["whole_files"]), (1, 101, 0))

        # Reuse the existing frontend TLS session across the credential change.
        with contextlib.closing(self.connect()) as conn:
            tls = conn.sock
            headers = {
                "Authorization": "Bearer " + (self.tokens / "worker.token").read_text().strip()
            }
            for expected in (200, 401):
                if expected == 401:
                    self.auth("revoke", "--name", "worker")
                conn.request("GET", "/v1/head?ref=shots", headers=headers)
                self.assertIs(conn.sock, tls)
                response = conn.getresponse()
                self.assertEqual(response.status, expected)
                response.read()
        self.cli("worker", "head", error="HTTP 401")
        self.assertEqual(self.cli("viewer", "head").decode().strip(), pin)
        self.assertEqual(self.cli("viewer", "head", "main").decode().strip(), base)


if __name__ == "__main__":
    unittest.main(verbosity=2)
