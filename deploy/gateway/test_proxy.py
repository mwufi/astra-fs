"""Exercise the shipped Caddyfile on loopback without a gateway or installed keys."""

import http.client
import os
import shutil
import socket
import ssl
import subprocess
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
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


class ProxyTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        results = HERE.parents[1] / "test-results"
        results.mkdir(exist_ok=True, mode=0o700)
        tmp = tempfile.TemporaryDirectory(dir=results)
        cls.addClassCleanup(tmp.cleanup)
        work = Path(tmp.name)
        cls.logs = work / "proxy.log"
        cls.upstream = ThreadingHTTPServer((ADDRESS, 0), Upstream)
        cls.upstream.requests = []
        cls.upstream.started = threading.Event()
        cls.upstream.release = threading.Event()
        threading.Thread(target=cls.upstream.serve_forever, daemon=True).start()
        cls.addClassCleanup(cls.upstream.server_close)
        cls.addClassCleanup(cls.upstream.shutdown)
        with socket.socket() as sock:
            sock.bind((ADDRESS, 0))
            cls.port = sock.getsockname()[1]
        config = (HERE / "Caddyfile").read_text()
        config = config.replace(":8443", f":{cls.port}").replace("/etc/astra-proxy/", "")
        config = config.replace(":8787", f":{cls.upstream.server_port}")
        (work / "Caddyfile").write_text(config)
        env = {"HOME": str(work), "PATH": os.environ["PATH"], "TMPDIR": str(work)}
        # An isolated disposable loopback certificate. Never access the host trust store.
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
                f"/CN={HOST}",
                "-addext",
                f"subjectAltName=DNS:{HOST}",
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
        ):
            if value in logs:
                raise AssertionError("proxy emitted request metadata")

    @classmethod
    def connect(cls):
        conn = http.client.HTTPSConnection(HOST, cls.port, context=cls.context)
        raw = socket.create_connection((ADDRESS, cls.port), timeout=3)
        conn.sock = cls.context.wrap_socket(raw, server_hostname=HOST)
        return conn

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


if __name__ == "__main__":
    unittest.main(verbosity=2)
