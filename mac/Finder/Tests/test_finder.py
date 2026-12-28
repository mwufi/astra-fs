"""Run from any directory with Python 3.10+ and a Swift 6 macOS toolchain."""

import base64
import concurrent.futures
import contextlib
import fcntl
import hashlib
import http.client
import http.server
import json
import os
import re
import secrets
import select
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
HERE = ROOT / "mac/Finder"
ROOT_URL = "/Astra%20FS/"
CONNECT = b'{"action":"connect","v":1}'
MIB = 1024 * 1024
LARGE = 16 * MIB + 19
PIN = "1b" * 32
ODD = "photos/été + %?#&<>.bin"
BLOB = "large.bin"
MOUNT = "--mount" in sys.argv
READ = "--mount-read" in sys.argv
REFERENCE = "--gateway" in sys.argv
FINDER = "--finder" in sys.argv
SAFE = "--safe-previews" in sys.argv


def entry(path, kind="file", size=0):
    item = {"path": path, "kind": kind, "mode": 420, "mtime": 1651234567890123456}
    if kind == "file":
        item["size"] = size
    return item


def contents(start, length):
    pattern = bytes(range(251))
    offset = start % len(pattern)
    return (pattern * (length // len(pattern) + 2))[offset : offset + length]


class Gateway(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        fixture = self.server.fixture
        parts = urllib.parse.urlsplit(self.path)
        params = urllib.parse.parse_qs(parts.query, strict_parsing=True)
        if self.headers.get("Authorization") != "Bearer " + fixture.token:
            return self.send_error(401)
        if parts.path == "/v1/tree" and params in ({"ref": ["main"]}, {"ref": [PIN]}):
            fixture.trees += 1
            body = json.dumps(fixture.tree).encode()
            self.send_response(200)
        elif parts.path == "/v1/file" and params.get("ref") == [PIN]:
            fixture.file_requests += 1
            name = params["path"][0]
            match = re.fullmatch(r"bytes=(\d+)-(\d+)", self.headers.get("Range", ""))
            if not match or name not in fixture.files:
                return self.send_error(400)
            start, last = map(int, match.groups())
            total = fixture.files[name]
            length = last + 1 - start
            if not (0 < length <= 8 * MIB and last < total):
                return self.send_error(416)
            if (name == BLOB and not READ and any(r[0] == name for r in fixture.reads)
                    and fixture.mode is None and self.headers.get("If-Match") != '"version-1"'):
                return self.send_error(412)
            fixture.reads.append((name, start, length))
            mode = fixture.mode
            if mode == "redirect":
                self.send_response(307)
                self.send_header("Location", "/forbidden")
                body = b""
            else:
                if name.endswith(".txt"):
                    body = (b"Astra fixture.\n" * (length // 15 + 2))[start % 15 : start % 15 + length]
                else:
                    body = contents(start, length)
                if mode == "short":
                    body = body[:-1]
                if mode == "extra":
                    body += b"!"
                if mode == "wrong":
                    total += 1
                self.send_response(200 if mode == "full" else 206)
                self.send_header("Content-Range", f"bytes {start}-{last}/{total}")
                if mode != "minimal":
                    self.send_header("ETag", '"version-2"' if mode == "changed" else '"version-1"')
                    self.send_header("X-Astra-Commit", PIN if mode != "moved" else "ff" * 32)
                    digest = hashlib.sha256(body).hexdigest() if mode != "corrupt" else "00" * 32
                    self.send_header("X-Astra-SHA256", digest)
        else:
            fixture.unexpected = True
            return self.send_error(400)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def line(pipe):
    if not select.select([pipe], [], [], 20)[0]:
        raise TimeoutError("Helper startup timed out")
    return pipe.readline().decode().strip()


class FinderTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        build = tempfile.TemporaryDirectory(prefix="astra-finder-tests-")
        cls.addClassCleanup(build.cleanup)
        cls.out = Path(build.name)
        subprocess.run([
            "xcrun", "swiftc", "-swift-version", "6", "-warnings-as-errors",
            "-module-cache-path", cls.out / "modules", "-parse-as-library", "-D", "ASTRA_FINDER_TEST",
            *sorted((HERE / "Sources").glob("*.swift")), HERE / "Finder.swift",
            "-o", cls.out / "astra-finder",
        ], check=True)
        subprocess.run([
            "xcrun", "swiftc", "-swift-version", "6", "-warnings-as-errors",
            "-module-cache-path", cls.out / "modules", "-parse-as-library", "-D", "ASTRA_FINDER_TEST",
            *sorted((HERE / "Sources").glob("*.swift")), HERE / "Tests/Bridge.swift",
            "-o", cls.out / "test-bridge",
        ], check=True)
        if FINDER:
            subprocess.run([
                "xcrun", "swiftc", "-module-cache-path", cls.out / "modules",
                HERE / "Tests/Reveal.swift", "-o", cls.out / "reveal",
            ], check=True)

    def setUp(self):
        # Never recursively remove a mount, even if an assertion fails.
        self.scratch = Path(tempfile.mkdtemp(prefix="astra-drive-", dir="/private/tmp")).resolve()
        self.env = {"HOME": str(self.scratch), "TMPDIR": str(self.scratch), "PATH": "/usr/bin:/bin"}
        self.sidebar = self.scratch / ".astra-fs/Sidebar/Astra FS"
        self.shortcut = self.sidebar / "Connect to Astra FS.astradrive"
        self.addCleanup(self.cleanup_sidebar)
        self.token = secrets.token_urlsafe(32)
        self.tree = {"commit": PIN, "entries": [
            entry("photos", "dir"), entry(ODD, size=100), entry(BLOB, size=LARGE),
            entry("empty"), entry("hidden-link", "link"),
        ]}
        self.mode = None
        self.files = {ODD: 100, BLOB: LARGE}
        self.trees = 0
        self.file_requests = 0
        self.reads = []
        self.unexpected = False
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Gateway)
        server.fixture = self
        self.origin = f"http://127.0.0.1:{server.server_port}"
        threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

    def cleanup_sidebar(self):
        with contextlib.suppress(FileNotFoundError):
            self.shortcut.unlink()
        for path in (self.sidebar, self.sidebar.parent, self.sidebar.parent.parent, self.scratch):
            with contextlib.suppress(FileNotFoundError):
                path.rmdir()

    def prepare(self, expected=0):
        result = subprocess.run([self.out / "astra-finder", "--prepare-sidebar"], env=self.env,
                                stdin=subprocess.DEVNULL, capture_output=True, check=False, timeout=5)
        self.assertEqual(result.returncode, expected, result.stderr)
        if expected:
            self.assertFalse(result.stdout)
            self.assertNotIn(str(self.scratch).encode(), result.stderr)
        else:
            self.assertEqual(json.loads(result.stdout), {"path": str(self.sidebar)})
            self.assertEqual(self.shortcut.read_bytes(), CONNECT)
            self.assertEqual(self.shortcut.stat().st_mode & 0o777, 0o600)
            self.assertEqual(self.shortcut.stat().st_nlink, 1)
            return self.shortcut.stat().st_ino

    def test_sidebar(self):
        shortcut = self.prepare()
        inode = self.sidebar.stat().st_ino
        self.assertEqual(self.prepare(), shortcut)
        self.assertEqual(self.sidebar.stat().st_ino, inode)
        for path in (self.sidebar, self.sidebar.parent, self.sidebar.parent.parent):
            self.assertEqual(path.stat().st_mode & 0o777, 0o700)
        self.assertFalse(self.trees)
        foreign = self.sidebar / "unrelated"
        foreign.write_text("keep")
        self.addCleanup(foreign.unlink)
        self.prepare(1)
        self.assertEqual(foreign.read_text(), "keep")

    def test_concurrent_shortcut_creation(self):
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            nodes = list(pool.map(lambda _: self.prepare(), range(8)))
        self.assertEqual(len(set(nodes)), 1)
        self.assertEqual(list(self.sidebar.iterdir()), [self.shortcut])
        self.assertEqual(list(self.sidebar.parent.iterdir()), [self.sidebar])
        self.assertFalse(self.trees)

    def native(self, *, valid=True):
        result = subprocess.run([self.out / "astra-finder", "--prepare-drive"], env=self.env,
                                stdin=subprocess.DEVNULL, capture_output=True, timeout=5)
        self.assertEqual(result.returncode, 0 if valid else 1, result.stderr)
        if valid:
            self.assertEqual(json.loads(result.stdout), {"path": str(self.sidebar)})
        else:
            self.assertFalse(result.stdout)
            self.assertNotIn(str(self.scratch).encode(), result.stderr)

    def test_native_favorite_fresh_and_repeated(self):
        self.native()
        point = self.sidebar / "Files"
        marker = point / self.shortcut.name
        self.addCleanup(point.rmdir)
        self.addCleanup(marker.unlink)
        self.assertEqual(list(self.sidebar.iterdir()), [point])
        self.assertEqual(point.stat().st_mode & 0o777, 0o700)
        self.assertEqual(marker.read_bytes(), CONNECT)
        before = [p.stat().st_ino for p in (self.sidebar, point, marker)]
        self.native()
        self.assertEqual(before, [p.stat().st_ino for p in (self.sidebar, point, marker)])
        lease = os.open(self.sidebar.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.native(valid=False)
        finally:
            os.close(lease)
        self.native()

    def test_native_favorite_migrates_only_its_own_action(self):
        inode = self.prepare()
        point = self.sidebar / "Files"
        outside = self.scratch / "outside"
        outside.mkdir()
        self.addCleanup(outside.rmdir)
        point.symlink_to(outside)
        self.native(valid=False)
        self.assertEqual(list(outside.iterdir()), [])
        point.unlink()
        point.mkdir(mode=0o700)
        self.addCleanup(point.rmdir)
        foreign = point / "unpublished"
        foreign.write_bytes(b"keep")
        self.native(valid=False)
        self.assertEqual(foreign.read_bytes(), b"keep")
        foreign.unlink()
        marker = point / self.shortcut.name
        marker.write_bytes(b"not a reconnect action")
        self.addCleanup(marker.unlink)
        self.native(valid=False)
        self.assertEqual(marker.read_bytes(), b"not a reconnect action")
        self.assertEqual(self.shortcut.stat().st_ino, inode)
        marker.unlink()
        self.native()
        self.assertEqual(marker.stat().st_ino, inode)
        self.assertFalse(self.shortcut.exists())

    def test_untrusted_shortcut(self):
        self.prepare()
        for body in (b"", CONNECT + b"\n", b'{"action":"replace","v":1}'):
            self.shortcut.write_bytes(body)
            self.prepare(1)
            self.assertEqual(self.shortcut.read_bytes(), body)
        self.shortcut.write_bytes(CONNECT)
        self.shortcut.chmod(0o644)
        self.prepare(1)
        self.assertEqual(self.shortcut.stat().st_mode & 0o777, 0o644)
        self.shortcut.chmod(0o600)
        target = self.scratch / "unrelated"
        self.shortcut.rename(target)
        self.addCleanup(target.unlink)
        for make in (self.shortcut.symlink_to, self.shortcut.hardlink_to):
            make(target)
            self.prepare(1)
            self.assertEqual(target.read_bytes(), CONNECT)
            self.shortcut.unlink()
        os.mkfifo(self.shortcut, 0o600)
        self.prepare(1)
        self.assertTrue(self.shortcut.is_fifo())
        self.shortcut.unlink()
        self.prepare()

    def test_unsafe_sidebar(self):
        self.prepare()
        for path in (self.sidebar, self.sidebar.parent, self.sidebar.parent.parent):
            path.chmod(0o755)
            try:
                self.prepare(1)
                self.assertEqual(path.stat().st_mode & 0o777, 0o755)
            finally:
                path.chmod(0o700)
            saved = path.with_name("saved")
            path.rename(saved)
            path.symlink_to(saved)
            try:
                self.prepare(1)
            finally:
                path.unlink()
                saved.rename(path)
        self.prepare()

    def test_slot_replacement(self):
        self.prepare()
        existing = self.sidebar / "Drive"
        existing.mkdir(mode=0o700)
        self.addCleanup(existing.rmdir)
        identity = existing.stat().st_ino
        subprocess.run([self.out / "test-bridge", "--slots"], env=self.env, stdin=subprocess.DEVNULL,
                       check=True, timeout=5)
        self.assertCountEqual(self.sidebar.iterdir(), [existing, self.shortcut])
        self.assertEqual(existing.stat().st_ino, identity)

    def test_abandoned_slot(self):
        self.prepare()
        # Kill only a test process holding an unmounted reservation. Never
        # strand a live WebDAV volume to exercise the cleanup path.
        with subprocess.Popen([self.out / "test-bridge", "--hold-slot"], env=self.env,
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE) as child:
            try:
                name = line(child.stdout)
                self.assertRegex(name, r"^Drive-[A-F0-9-]{36}$")
                slot = self.sidebar / name
                self.prepare(1)
                self.assertTrue(slot.is_dir())
            finally:
                child.kill()
                child.wait(timeout=5)
        foreign = slot / "preserve"
        foreign.write_text("keep")
        self.prepare(1)
        self.assertEqual(foreign.read_text(), "keep")
        foreign.unlink()
        self.prepare()
        self.assertFalse(slot.exists())
        # An existing directory with the same name carries no matching lease.
        slot.mkdir(mode=0o700)
        self.addCleanup(slot.rmdir)
        self.prepare(1)
        self.assertTrue(slot.is_dir())

    def tearDown(self):
        self.assertFalse(self.unexpected)

    @contextlib.contextmanager
    def bridge(self, safe=False):
        args = [self.out / "test-bridge", self.origin]
        if safe:
            args.append("--safe-previews")
        with subprocess.Popen(args, stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE) as process:
            try:
                process.stdin.write((self.token + "\n").encode())
                process.stdin.flush()
                self.host, secret = line(process.stdout).split()
                self.auth = "Basic " + base64.b64encode(("astra:" + secret).encode()).decode()
                yield
            finally:
                process.stdin.close()
                process.wait(timeout=5)

    def request(self, target=BLOB, method="GET", status=200, **fields):
        client = http.client.HTTPConnection(self.host, timeout=8)
        with contextlib.closing(client):
            headers = {"Authorization": self.auth, **fields}
            client.request(method, ROOT_URL + target, headers=headers)
            response = client.getresponse()
            self.assertEqual(response.status, status)
            return response.headers, response.read()

    def test_metadata(self):
        self.tree["entries"].append(entry("", "dir"))
        with self.bridge():
            self.request("", "OPTIONS")
            _, xml = self.request("", "PROPFIND", 207, Depth="1")
            hrefs = [e.text for e in ET.fromstring(xml).iter("{DAV:}href")]
            self.assertEqual(hrefs, [ROOT_URL + child for child in ("", "photos/", "large.bin", "empty")])
            _, xml = self.request("photos/", "PROPFIND", 207, Depth="1")
            hrefs = [urllib.parse.unquote(e.text) for e in ET.fromstring(xml).iter("{DAV:}href")]
            self.assertEqual(hrefs, ["/Astra FS/photos/", "/Astra FS/" + ODD])
            headers, body = self.request(method="HEAD")
            self.assertEqual(int(headers["Content-Length"]), LARGE)
            self.assertEqual(body, b"")
            self.assertEqual(self.request("empty")[1], b"")
            self.assertEqual(self.reads, [])
            self.mode = "minimal"
            self.assertEqual(self.request(urllib.parse.quote(ODD))[1], contents(0, 100))
            self.assertEqual(self.reads, [(ODD, 0, 100)])

    def test_access(self):
        with self.bridge():
            for method in ("OPTIONS", "HEAD", "GET", "PROPFIND"):
                self.request(method=method, status=401, Authorization="")
                self.request(method=method, status=401, Authorization="Bearer " + self.token)
            self.request(status=403, Host="other.example")
            self.request(status=403, Origin="https://other.example")
            for method in ("PUT", "DELETE", "LOCK", "MOVE", "COPY", "MKCOL", "PROPPATCH"):
                self.request(method=method, status=405)
            for target in ("../x", "%2E%2e/x", "%2fetc", "x//x", "a%5Cb", "a%00b", "%", "?name=x"):
                self.request(target, status=400)
            self.request("hidden-link", status=404)
            self.request("missing", status=404)
            self.request("", "PROPFIND", 403, Depth="infinity")
            self.assertFalse(self.reads)

    def test_ranges(self):
        with self.bridge():
            self.tree["commit"] = "ff" * 32
            for span, start, length in [
                (f"{LARGE-4096}-{LARGE-1}", LARGE-4096, 4096),
                ("-5", LARGE-5, 5), (f"{LARGE-3}-", LARGE-3, 3),
                (f"{LARGE-3}-{2**63-1}", LARGE-3, 3),
            ]:
                headers, data = self.request(status=206, Range="bytes=" + span)
                self.assertEqual(data, contents(start, length))
                self.assertEqual(headers["Content-Range"], f"bytes {start}-{start+length-1}/{LARGE}")
                self.assertEqual(self.reads[-1], (BLOB, start, length))
            self.assertEqual(len(self.reads), 4)
            for bad in ("0-1,3-5", "5-4", "-0", str(LARGE)+"-", "x-y", "0-"+str(2**63)):
                headers, _ = self.request(status=416, Range="bytes=" + bad)
                self.assertEqual(headers["Content-Range"], f"bytes */{LARGE}")
            self.request("empty", status=416, Range="bytes=0-")
            self.assertEqual(len(self.reads), 4)
            self.reads.clear()
            self.assertEqual(self.request()[1], contents(0, LARGE))
            self.assertEqual(sum(r[2] for r in self.reads), LARGE)
            self.assertLessEqual(max(r[2] for r in self.reads), 8 * MIB)
            self.assertEqual(self.trees, 1)

    def test_invalid_gateway_response(self):
        with self.bridge():
            self.request(status=206, Range="bytes=0-1")
            for mode in ("wrong", "short", "full", "redirect", "extra", "changed", "moved", "corrupt"):
                self.mode = mode
                self.request(status=502, Range="bytes=2-5")

    def test_safe_previews(self):
        movies = ["clip.Mp4", "trailer.m4V", "dir/e\u0301 空間 + \"?#%.MoV", "m" * 241 + ".mov"]
        protected = [*movies, "large.raw", BLOB]
        self.tree["entries"] = [
            entry("dir", "dir"), *(entry(path, size=i) for i, path in enumerate(movies)),
            entry("large.raw", size=8 * MIB + 1), entry(BLOB, size=LARGE),
            entry("direct", size=8 * MIB), entry("also.mp4.txt", size=5),
            entry("folder.mov", "dir"), entry("link.mp4", "link"),
        ]
        self.files.update({"direct": 8 * MIB, "also.mp4.txt": 5})
        with self.bridge(safe=True):
            self.tree["commit"] = "ff" * 32
            for directory in ("", "dir/"):
                _, raw = self.request(directory, "PROPFIND", 207, Depth="1")
                xml = ET.fromstring(raw)
                hrefs = [urllib.parse.unquote(e.text) for e in xml.iter("{DAV:}href")]
                for path in protected:
                    if directory == ("dir/" if path.startswith("dir/") else ""):
                        self.assertIn("/Astra FS/" + path + ".astrafile", hrefs)
                        self.assertNotIn("/Astra FS/" + path, hrefs)
                if directory == "":
                    self.assertIn("/Astra FS/folder.mov/", hrefs)
                    self.assertNotIn("/Astra FS/link.mp4.astrafile", hrefs)
            for original in protected:
                raw = urllib.parse.quote(original)
                target = raw + ".astrafile"
                for method in ("GET", "HEAD", "PROPFIND"):
                    self.request(raw, method, 404)
                _, data = self.request(target)
                self.assertEqual(json.loads(data), {"v": 1, "commit": PIN, "path": original})
                self.assertNotIn(self.token.encode(), data)
                self.assertNotIn(self.origin.encode(), data)
                headers, body = self.request(target, "HEAD")
                self.assertEqual(int(headers["Content-Length"]), len(data))
                self.assertFalse(body)
                _, xml = self.request(target, "PROPFIND", 207, Depth="0")
                self.assertEqual(ET.fromstring(xml).find(".//{DAV:}getcontentlength").text, str(len(data)))
                headers, part = self.request(target, status=206, Range="bytes=7-21")
                self.assertEqual(part, data[7:22])
                self.assertEqual(headers["Content-Range"], f"bytes 7-21/{len(data)}")
                self.assertEqual(self.request(target, status=206, Range="bytes=-8")[1], data[-8:])
                self.request(target, status=416, Range=f"bytes={len(data)}-")
                self.request(target, "PUT", 405)
            self.assertEqual(self.trees, 1)
            self.assertEqual(self.file_requests, 0)
            self.assertEqual(self.request("direct", status=206, Range="bytes=2-5")[1], contents(2, 4))
            self.assertEqual(self.request("also.mp4.txt")[1], b"Astra")
            self.assertEqual(self.reads, [("direct", 2, 4), ("also.mp4.txt", 0, 5)])

    def test_safe_preview_collisions(self):
        for entries in (
            [entry("cut.mp4"), entry("cut.mp4.astrafile")],
            [entry("cut.mp4.astrafile", "dir"), entry("cut.mp4")],
            [entry("cut.mp4"), entry("Cut.MP4.ASTRAFILE", "link")],
            [entry("Cut.mp4"), entry("cut.mp4")],
            [entry("é.mov"), entry("e\u0301.mov.astrafile")],
            [entry("untrusted.ASTRAFILE", size=100)],
            [entry("é" * 121 + ".mov")],  # 246 UTF-8 bytes become 256.
            [entry("x" * 256, size=LARGE)],
        ):
            self.tree["entries"] = entries
            self.rejected(self.origin, "main", "--safe-previews")
        self.rejected(self.origin, "main", "--safe-preview")
        self.rejected(self.origin, "--safe-previews")
        self.assertFalse(self.file_requests)

    def test_invalid_trees(self):
        for entries in (
            [entry("../file")], [entry("/abs")], [entry("orphan/file")], [entry("negative", size=-1)],
            [entry("link", "link"), entry("link/file")], [entry("e\u0301"), entry("é")],
        ):
            self.tree["entries"] = entries
            self.rejected(self.origin)
        self.tree = {"commit": "main", "entries": []}
        self.rejected(self.origin)
        self.rejected("http://example.invalid")
        self.rejected(self.origin + "/?key=value")

    def rejected(self, origin, *args):
        process = subprocess.run([self.out / "astra-finder", origin, *args], env=self.env, input=(self.token + "\n").encode(),
                                 capture_output=True, check=False, timeout=5)
        self.assertEqual(process.returncode, 1)
        self.assertFalse(process.stdout)
        self.assertNotIn(self.token.encode(), process.stderr)

    @unittest.skipUnless(REFERENCE, "local reference gateway requires --gateway")
    def test_gateway(self):
        sys.path.insert(0, str(ROOT / "tests"))
        from test_astra_gateway import GatewayTest

        service = GatewayTest()
        self.addCleanup(service.doCleanups)
        service.setUp()
        host, port = service.server.server_address
        self.origin = f"http://{host}:{port}"
        self.token = (service.tokens / "viewer.token").read_text().strip()
        name = "photos/A + 日 ?.bin"
        target = urllib.parse.quote(name)
        data = contents(0, 9 * MIB + 31)
        pin = service.publish(service.spec(name, data), data)
        with self.bridge(safe=True):
            _, document = self.request(target + ".astrafile")
            self.assertEqual(json.loads(document), {"v": 1, "commit": pin, "path": name})
            self.assertEqual(self.request(target + ".astrafile", status=206, Range="bytes=-3")[1], document[-3:])
            self.request(target, status=404)
            self.assertEqual(service.json("GET", "/v1/meter")["file_bytes"], 0)
        with self.bridge():
            service.publish(service.spec(name, b"latest", base=pin), b"latest")
            headers, _ = self.request(target, "HEAD")
            self.assertEqual(int(headers["Content-Length"]), len(data))
            self.assertEqual(service.json("GET", "/v1/meter")["file_bytes"], 0)
            self.assertEqual(self.request(target, status=206, Range="bytes=-4096")[1], data[-4096:])
            self.assertEqual(service.json("GET", "/v1/meter")["file_bytes"], 4096)
            self.assertEqual(self.request(target)[1], data)
            counts = service.json("GET", "/v1/meter")
            self.assertEqual(counts["file_bytes"], len(data) + 4096)
            self.assertEqual(counts["ranges"], 7)
            self.assertEqual(counts["whole_files"], 0)

    @unittest.skipUnless(MOUNT or READ or FINDER, "temporary volume requires --mount, --mount-read or --finder")
    def test_volume(self):
        if FINDER:
            self.files = {"report.txt": LARGE, "clip.MoV" if SAFE else "notes.txt": 512 * 1024}
            self.tree["entries"] = [entry(name, size=size) for name, size in self.files.items()]
        self.prepare()
        identity = self.sidebar.stat().st_ino
        self.shortcut.unlink()  # Upgrade a previously empty Favorites folder.
        args = [self.out / "astra-finder", self.origin]
        if SAFE:
            args.extend([PIN, "--safe-previews"])
        with subprocess.Popen(args, env=self.env, stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE) as process:
            try:
                process.stdin.write((self.token + "\n").encode())
                process.stdin.close()
                ready = line(process.stdout)
                self.assertTrue(ready, "Helper exited before reporting a mount")
                info = json.loads(ready)
                self.assertEqual(info["commit"], PIN)
                path = Path(info["path"])
                self.assertEqual(path.parent, self.sidebar)
                self.assertRegex(path.name, r"^Drive-[A-F0-9-]{36}$")
                self.assertEqual(self.shortcut.exists(), SAFE)
                shortcut = self.prepare()
                mounts = subprocess.check_output(["/sbin/mount", "-t", "webdav"], text=True)
                volume = next(row for row in mounts.splitlines() if f" on {path} " in row)
                self.assertIn("read-only", volume)
                self.assertIn("noexec", volume)
                self.assertEqual("nobrowse" in volume, not SAFE)
                address = urllib.parse.urlsplit(volume.split()[0])
                self.assertEqual(address.hostname, "127.0.0.1")
                self.assertIsNone(address.username)
                self.assertIsNone(address.password)
                self.assertEqual(address.path, ROOT_URL)
                self.assertFalse(address.query)
                self.host = address.netloc
                self.auth = ""
                self.request("", "PROPFIND", 401, Depth="1")
                self.assertFalse(self.reads)
                if FINDER:
                    selection = "report.txt.astrafile" if SAFE else "report.txt"
                    subprocess.run([self.out / "reveal", path / selection], check=True, timeout=12)
                    time.sleep(6)
                    if SAFE:
                        self.assertEqual(self.file_requests, 0)
                    for name, size in self.files.items():
                        spans = [(a, n) for item, a, n in self.reads if item == name]
                        covered = 0
                        for start, length in sorted(spans):
                            if start <= covered:
                                covered = max(covered, start + length)
                        print(f"Finder preview {name}, contiguous bytes {covered}/{size}, ranges {spans}", flush=True)
                elif READ:
                    try:
                        data = subprocess.check_output([
                            sys.executable, "-c",
                            ("import os,sys; fd=os.open(sys.argv[1],os.O_RDONLY); "
                             "os.write(1,os.pread(fd,4096,int(sys.argv[2])))"),
                            path / BLOB, str(LARGE - 4096),
                        ], timeout=30)
                    finally:
                        print("Gateway reads for a 4096-byte mounted tail read", self.reads, flush=True)
                    self.assertEqual(data, contents(LARGE-4096, 4096))
                    self.assertTrue(self.reads)
                    subprocess.run(["/bin/ls", "-1", path], check=True, timeout=10)
            finally:
                if process.poll() is None:
                    process.terminate()
                process.wait(timeout=30)
            self.assertEqual(process.returncode, 0)
            self.assertFalse(path.exists())
            self.assertEqual(self.shortcut.stat().st_ino, shortcut)
            self.assertEqual(self.prepare(), shortcut)
            self.assertEqual(self.sidebar.stat().st_ino, identity)
            diagnostics = process.stderr.read()
            self.assertNotIn(self.token.encode(), diagnostics)
            self.assertEqual(b"Direct mode" in diagnostics, not SAFE)


if __name__ == "__main__":
    if SAFE and READ:
        sys.exit("The POSIX read probe requires a direct volume")
    if FINDER and READ:
        sys.exit("Run --finder and --mount-read separately for independent measurements")
    unittest.main(argv=[sys.argv[0]], verbosity=2)
