"""Headless macOS fetch checks. Use only ephemeral fixture data and IPv4 loopback."""

import hashlib
import os
import platform
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

HERE = Path(__file__).resolve().parent
SOURCES = HERE.parent
ROOT = SOURCES.parents[1]
sys.path.insert(0, str(ROOT / "tests"))
import test_astra_sync

PIN = "b" * 64
PATH = "scenes/渚 + #.blend"
SIZE = (5 << 30) + 5907
OFF = 4 << 30
BLOCK = 2 << 20


def fixture(start, end):
    return bytes(
        (p ^ (p >> 8) ^ (p >> 16) ^ (p >> 24) ^ (p >> 32)) & 255
        for p in range(start, end)
    )


class Gateway(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        url = urlsplit(self.path)
        query = parse_qs(url.query)
        name = query.get("path", [""])[0]
        requested = self.headers.get("Range")
        self.server.seen.append((name, requested))
        if (
            url.path != "/v1/file"
            or query != {"path": [name], "ref": [PIN]}
            or self.headers.get("Authorization") != "Bearer astra_v1_" + PIN
            or self.headers.get("Accept-Encoding") != "identity"
        ):
            self.server.issues.append("incorrect pin, path, credentials or encoding")
            return self.send_error(400)

        if name == "full":
            size = BLOCK + 75
            start, end = (
                (0, BLOCK) if requested == f"bytes=0-{BLOCK - 1}" else (BLOCK, size)
            )
        else:
            size = SIZE
            start, end = OFF, OFF + 16384
        if requested != f"bytes={start}-{end - 1}":
            self.server.issues.append(f"wrong extent {requested}")
            return self.send_error(416)
        failures = {"expired": 401, "denied": 403, "absent": 404, "busy": 503}
        if name in failures:
            return self.send_error(failures[name])
        if name == "redirect":
            self.send_response(302)
            self.send_header("Location", "/must-not-follow")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return

        body = fixture(start, end)
        self.send_response(200 if name == "status" else 206)
        self.send_header("X-Astra-Commit", "a" * 64 if name == "pin" else PIN)
        self.send_header(
            "X-Astra-SHA256",
            "0" * 64 if name == "digest" else hashlib.sha256(body).hexdigest(),
        )
        first = start + (name == "range")
        self.send_header("Content-Range", f"bytes {first}-{end - 1}/{size}")
        self.send_header("Content-Length", str(len(body) + (name == "length")))
        self.end_headers()
        if name == "hang":
            self.wfile.write(body[:7])
            (self.server.scratch / "started").touch()
            self.connection.settimeout(4)
            try:
                if self.connection.recv(1) != b"":
                    self.server.issues.append("unexpected request bytes")
            except ConnectionResetError:
                pass
            except TimeoutError:
                self.server.issues.append("transport still open after cancellation")
            (self.server.scratch / "stopped").touch()
            return
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            if name in (PATH, "full"):
                self.server.issues.append("healthy read disconnected")


@unittest.skipUnless(sys.platform == "darwin", "macOS File Provider")
class ProviderChecks(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        work = tempfile.TemporaryDirectory()
        cls.addClassCleanup(work.cleanup)
        cls.home = Path(work.name).resolve()

    def isolated(self, home):
        return {
            "HOME": str(home),
            "CFFIXED_USER_HOME": str(home),
            "TMPDIR": str(home),
            "PATH": os.environ["PATH"],
            "LANG": "en_US.UTF-8",
            "NO_PROXY": "127.0.0.1,localhost",
        }

    def build(self, name, files):
        binary = self.home / name
        subprocess.run(
            [
                "xcrun",
                "swiftc",
                "-module-cache-path",
                self.home / "modules",
                "-target",
                f"{platform.machine()}-apple-macosx14.0",
                "-swift-version",
                "6",
                "-application-extension",
                "-parse-as-library",
                "-O",
                "-warnings-as-errors",
                "-D",
                "ASTRA_TEST",
                SOURCES.parent / "App" / "WorkspaceAPI.swift",
                SOURCES / "AstraProviderIndex.swift",
                *(SOURCES / (file + ".swift") for file in files),
                HERE / (name + ".swift"),
                "-o",
                binary,
            ],
            cwd=self.home,
            env=self.isolated(self.home),
            check=True,
            timeout=120,
        )
        return binary

    def test_index(self):
        subprocess.run(
            [self.build("ProviderIndexChecks", [])],
            cwd=self.home,
            env=self.isolated(self.home),
            timeout=30,
            check=True,
        )

    def test_fetch(self):
        binary = self.build(
            "FetchChecks", ["AstraFetchHandler", "AstraFetchRecovery", "IndexBridge"]
        )
        private = self.home
        work = private / "output"
        work.mkdir(mode=0o700)
        env = self.isolated(private)
        with ThreadingHTTPServer(("127.0.0.1", 0), Gateway) as server:
            server.scratch = private
            server.seen = []
            server.issues = []
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                subprocess.run(
                    [str(binary), str(work), str(server.server_port)],
                    cwd=private,
                    env=env,
                    check=True,
                    timeout=30,
                )
            finally:
                server.shutdown()
                thread.join()
            assert not server.issues, server.issues
            region = f"bytes={OFF}-{OFF + 16383}"
            expected = [
                (name, region)
                for name in (
                    PATH,
                    "pin",
                    "digest",
                    "range",
                    "status",
                    "length",
                    "redirect",
                    "expired",
                    "denied",
                    "absent",
                    "busy",
                )
            ]
            expected.extend(
                [
                    ("full", f"bytes=0-{BLOCK - 1}"),
                    ("full", f"bytes={BLOCK}-{BLOCK + 74}"),
                    ("hang", region),
                ]
            )
            assert server.seen == expected, server.seen
            assert not list(work.iterdir())
            print(
                f"PASS {len(server.seen)} verified loopback requests, cancellation closed the socket"
            )

    def fixture(self, binary):
        peer = test_astra_sync.SyncTest()
        self.addCleanup(peer.doCleanups)
        peer.setUp()
        peer.seed()
        baseline = peer.meter()
        home = peer.root.resolve()
        subprocess.run(
            [binary, peer.api.origin],
            env=self.isolated(home),
            cwd=home,
            timeout=45,
            check=True,
        )
        end = peer.meter()
        peer.invoke(peer.a)
        return peer.a, {
            k: end[k] - baseline[k] for k in ("file_bytes", "ranges", "whole_files")
        }

    def test_writer(self):
        folder, _ = self.fixture(
            self.build("ProviderWriterChecks", ["AstraProviderWriter"])
        )
        self.assertEqual(
            {p.name for p in folder.iterdir()}, {"A", "B", "note.txt", "new.txt"}
        )
        self.assertEqual((folder / "new.txt").read_bytes(), b"fresh")

    def test_extension(self):
        folder, counts = self.fixture(
            self.build(
                "ExtensionChecks",
                [
                    "AstraProviderWriter",
                    "AstraFetchHandler",
                    "AstraFetchRecovery",
                    "IndexBridge",
                    "AstraDomain",
                    "AstraExtension",
                ],
            )
        )
        self.assertEqual(counts, {"file_bytes": 8218, "ranges": 5, "whole_files": 0})
        self.assertEqual(
            {p.name for p in folder.iterdir()}, {"A real file.blend", "note.txt"}
        )
        self.assertEqual((folder / "A real file.blend").read_bytes(), b"from peer")


if __name__ == "__main__":
    unittest.main(verbosity=2)
