"""Run the shipping Swift workspace client against a disposable reference gateway."""

from __future__ import annotations

import contextlib
import hashlib
import http.client
import http.server
import json
import platform
import random
import select
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parents[2]
BLOCK = 8 << 20
PIN = "a" * 64
OTHER = "b" * 64


class BadGateway(http.server.BaseHTTPRequestHandler):
    """HTTP faults that the real server must never emit. No live token goes here."""

    def log_message(self, *args):
        pass

    def reply(self, value):
        data = json.dumps(value).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):
        self.rfile.read(int(self.headers["Content-Length"]))
        stage = {"id": "1" * 32, "offset": 0, "chunk_size": BLOCK, "commit": None}
        if self.path == "/v1/uploads":
            return self.reply(stage)
        if self.path == f"/v1/uploads/{stage['id']}/commit":
            self.server.seen.add("receipt")
            # A plausible ID with the wrong final byte count.
            return self.reply(stage | {"offset": 1, "commit": OTHER})
        self.send_error(404)

    def do_GET(self):
        url = urlsplit(self.path)
        if url.path == "/redirected":
            self.server.redirected.set()
            return self.send_error(403)
        if url.path == "/v1/tree":
            return self.reply({"commit": OTHER, "entries": []})
        if url.path == "/v1/branches":
            return self.reply({"branches": ["main", "bad/name"]})
        if url.path == "/v1/log":
            row = {"id": OTHER, "time_ns": 0, "message": ""}
            if parse_qs(url.query)["ref"] == [PIN]:
                return self.reply({"commits": [row]})
            return self.reply({"commits": [row, row | {"id": "invalid"}]})
        if url.path != "/v1/file":
            return self.send_error(404)
        case = parse_qs(url.query)["path"][0]
        self.server.seen.add(case)
        if case == "redirect":
            self.send_response(302)
            self.send_header("Location", "/redirected")
            self.end_headers()
            return
        self.send_response(200 if case == "ignored" else 206)
        self.send_header("Content-Type", "application/octet-stream")
        if case == "encoded":
            self.send_header("Content-Encoding", "x-test")
        self.send_header("Content-Range", "bytes 1-3/8" if case == "span" else "bytes 2-4/8")
        self.send_header("Content-Length", str(2 << 30) if case == "oversize" else "3")
        self.send_header("X-Astra-Commit", OTHER if case == "wrong-pin" else PIN)
        if case != "no-hash":
            self.send_header(
                "X-Astra-SHA256", OTHER if case == "hash" else hashlib.sha256(b"abc").hexdigest()
            )
        self.end_headers()
        if case in ("stall", "oversize"):
            # While the socket is open, a rejected header or cancelled task must
            # wake the Swift caller without waiting for another body chunk.
            self.wfile.write(b"a")
            if case == "stall":
                self.server.started.touch()
            self.server.release.wait(10)
        else:
            self.wfile.write(b"abc")


@contextlib.contextmanager
def gateway(home, env, *, max_upload=BLOCK * 2):
    auth = ["--auth-file", "clients.json", "--output-dir", "tokens"]
    for args in (
        ["init"],
        ["add", "--name", "renderer", "--branch", "render", "--allow-fork", "--subtree", "clips"],
    ):
        subprocess.run(
            [sys.executable, "-IB", ROOT / "scripts/astra_auth.py", *args, *auth],
            env=env,
            cwd=home,
            check=True,
            timeout=15,
            stdout=subprocess.DEVNULL,
        )
    command = [
        sys.executable,
        "-IB",
        ROOT / "scripts/astra_gateway.py",
        "--reference",
        "--init",
        "--port",
        "0",
        "--store",
        "objects",
        "--state",
        "state",
        "--auth-file",
        "clients.json",
        "--max-upload-bytes",
        str(max_upload),
        "--trace",
    ]
    with (
        (home / "trace").open("w") as trace,
        subprocess.Popen(command, env=env, cwd=home, stdout=subprocess.PIPE, stderr=trace) as proc,
    ):
        try:
            if not select.select([proc.stdout], [], [], 15)[0] or not (
                line := proc.stdout.readline()
            ):
                raise RuntimeError(
                    "Reference gateway failed to start. " + (home / "trace").read_text()
                )
            info = json.loads(line)
            if info["listen"] != "127.0.0.1" or info["engine"] != "reference":
                raise RuntimeError("Unexpected gateway configuration")
            yield info["port"]
        finally:
            proc.terminate()
            try:
                proc.wait(8)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
                raise


@contextlib.contextmanager
def faulty_gateway(home):
    with http.server.ThreadingHTTPServer(("127.0.0.1", 0), BadGateway) as server:
        server.seen = set()
        server.redirected = threading.Event()
        server.release = threading.Event()
        server.started = home / "waiting"
        thread = threading.Thread(target=server.serve_forever, args=(0.02,))
        thread.start()
        try:
            yield server
        finally:
            server.release.set()
            server.shutdown()
            thread.join(5)


@unittest.skipUnless(sys.platform == "darwin", "Requires the macOS SDK and Swift")
class WorkspaceClient(unittest.TestCase):
    def test_workspace_api(self):
        with tempfile.TemporaryDirectory(prefix="astra-client-") as folder:
            home = Path(folder)
            env = {
                "HOME": folder,
                "CFFIXED_USER_HOME": folder,
                "ASTRA_TEST_PYTHON": sys.executable,
                "TMPDIR": folder,
                "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
                "LANG": "en_US.UTF-8",
                "NO_PROXY": "127.0.0.1,localhost,::1",
            }
            subprocess.run(
                [
                    "xcrun",
                    "--sdk",
                    "macosx",
                    "swiftc",
                    "-swift-version",
                    "5",
                    "-parse-as-library",
                    "-warnings-as-errors",
                    "-target",
                    f"{platform.machine()}-apple-macosx14.0",
                    ROOT / "mac/App/WorkspaceAPI.swift",
                    ROOT / "mac/App/Helpers.swift",
                    ROOT / "mac/App/R2Account.swift",
                    ROOT / "mac/Tests/WorkspaceAPIChecks.swift",
                    "-o",
                    "checks",
                ],
                cwd=home,
                env=env,
                check=True,
                timeout=240,
            )
            data = random.Random(43).randbytes(BLOCK + 273)
            (home / "source.bin").write_bytes(data)
            (home / "replacement").write_bytes(b"updated")
            (home / "empty").touch()
            with gateway(home, env) as port, faulty_gateway(home) as bad:
                subprocess.run(
                    [
                        home / "checks",
                        f"http://127.0.0.1:{port}",
                        f"http://127.0.0.1:{bad.server_port}",
                    ],
                    cwd=home,
                    env=env,
                    check=True,
                    timeout=90,
                )
                self.assertFalse(bad.redirected.is_set())
                self.assertEqual(
                    bad.seen,
                    {
                        "redirect",
                        "span",
                        "ignored",
                        "hash",
                        "no-hash",
                        "oversize",
                        "encoded",
                        "stall",
                        "receipt",
                        "wrong-pin",
                    },
                )
                token = (home / "tokens/viewer.token").read_text().strip()
                with contextlib.closing(
                    http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                ) as conn:
                    conn.request("GET", "/v1/meter", headers={"Authorization": "Bearer " + token})
                    meter = json.loads(conn.getresponse().read())
                # Cancelling after one acknowledged block, then resuming and replaying
                # the receipt must put those bytes exactly once.
                self.assertEqual(
                    meter["upload_bytes"],
                    len(data) + len(b"updated") + len(b"after!") + len(b"before"),
                )
                self.assertEqual(meter["whole_files"], 0)
            self.assertEqual((home / "exported").read_bytes(), data)
            self.assertEqual((home / "exported").stat().st_mode & 0o777, 0o600)
            self.assertFalse((home / "cancelled").exists())
            self.assertFalse(list(home.glob(".astra-*")))
            reads = [json.loads(line) for line in (home / "trace").read_text().splitlines()]
            self.assertEqual(
                [(r["offset"], r["length"]) for r in reads],
                [
                    # Four exact reads, including a frame seam and a block seam.
                    (0, 1),
                    (131070, 7),
                    (BLOCK - 3, 7),
                    (len(data) - 23, 23),
                    # A cancelled export, a losing writer and a successful export.
                    (0, BLOCK),
                    (0, BLOCK),
                    (BLOCK, 273),
                    (0, BLOCK),
                    (BLOCK, 273),
                    # New bytes, old pin and the recovered upload.
                    (0, 7),
                    (len(data) - 23, 23),
                    (0, 6),
                ],
            )
            self.assertEqual(sum(r["length"] for r in reads), meter["file_bytes"])
            self.assertEqual(len(reads), meter["ranges"])


if __name__ == "__main__":
    unittest.main()
