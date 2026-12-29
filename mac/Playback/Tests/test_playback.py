"""Real macOS decoder, AVPlayer and failure tests against a loopback-only gateway."""

import hashlib
import json
import platform
import re
import subprocess
import tempfile
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

PLAYBACK = Path(__file__).resolve().parents[1]
RESULTS = PLAYBACK.parents[1] / "test-results" / "playback"
REF = "af" * 32
TARGET = f"/v1/file?ref={REF}&path=movie%2F%2B%20%26%20%E6%B5%B7.mp4"
ETAG = '"fixture-v1"'
PAGE = 128 * 1024


class Gateway(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        server = self.server
        server.paths.append(self.path)
        match = re.fullmatch(r"bytes=(\d+)-(\d+)", self.headers.get("Range", ""))
        if (not match or self.path != TARGET
                or self.headers.get("Authorization") != "Bearer loopback-fixture"
                or self.headers.get("Accept-Encoding") != "identity"
                or self.headers.get("If-Match") != (ETAG if server.reads else None)):
            self.send_error(400)
            return
        start, end = map(int, match.groups())
        size = len(server.movie)
        if not (0 <= start <= end < size and end - start < 8 * PAGE):
            self.send_error(416)
            return

        server.reads.append((start, end))
        fault = server.fault
        body = server.movie[start : end + 1]
        headers = {
            "ETag": ETAG,
            "Content-Type": "video/mp4",
            "Content-Length": str(len(body)),
            "Content-Range": f"bytes {start}-{end}/{size}",
            "X-Astra-Commit": REF,
            "X-Astra-SHA256": hashlib.sha256(body).hexdigest(),
        }
        status = 206
        if fault == "redirect":
            status = 307
            headers["Location"] = "/must-never-follow"
        elif fault == "whole":
            status = 200
            headers["Content-Length"] = str(size)
        elif fault == "length":
            headers["Content-Length"] = str(len(body) + 1)
        elif fault == "range":
            headers["Content-Range"] = f"bytes {start + 1}-{end + 1}/{size}"
        elif fault == "total":
            headers["Content-Range"] = f"bytes {start}-{end}/{size + 1}"
        elif fault == "encoding":
            headers["Content-Encoding"] = "gzip"
        elif fault == "commit":
            headers["X-Astra-Commit"] = "0" * 64
        elif fault == "no-commit":
            del headers["X-Astra-Commit"]
        elif fault == "no-checksum":
            del headers["X-Astra-SHA256"]
        elif fault == "corrupt":
            body = body[:-1] + bytes([body[-1] ^ 1])
        elif fault == "missing":
            del headers["ETag"]
        elif fault == "weak":
            headers["ETag"] = "W/" + ETAG
        elif fault == "changed" and len(server.reads) > 1:
            headers["ETag"] = '"fixture-v2"'
        elif fault == "short":
            body = body[:-1]
        self.send_response(status)
        for name, value in headers.items():
            self.send_header(name, value)
        self.end_headers()
        try:
            if fault == "slow" or (fault == "supersede" and 0.6 < start / size < 0.75):
                self.wfile.write(body[:4096])
                time.sleep(0.5)
                body = body[4096:]
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass


class PlaybackTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        RESULTS.mkdir(exist_ok=True, parents=True)
        temp = tempfile.TemporaryDirectory(dir=RESULTS)
        cls.addClassCleanup(temp.cleanup)
        work = Path(temp.name)
        cls.proof = work / "playback-proof"
        cls.checks = work / "player-checks"
        for main, binary in [("Proof/PlaybackProof.swift", cls.proof), ("Tests/PlayerChecks.swift", cls.checks)]:
            subprocess.run([
                "swiftc", "-swift-version", "5", "-warnings-as-errors",
                "-target", f"{platform.machine()}-apple-macosx14.0",
                *sorted((PLAYBACK / "Sources").glob("*.swift")), PLAYBACK / main,
                "-o", binary,
            ], check=True, timeout=120)

        movie = work / "movie.mp4"
        # Keep moov at EOF to exercise noncontiguous metadata reads on cold open.
        subprocess.run([
            "ffmpeg", "-loglevel", "error", "-nostdin", "-f", "lavfi",
            "-i", "testsrc2=size=640x360:rate=12:duration=80", "-an",
            "-c:v", "libx264", "-threads", "2", "-preset", "ultrafast",
            "-g", "12", "-crf", "18", "-pix_fmt", "yuv420p", movie,
        ], check=True, timeout=60)
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Gateway)
        cls.server.movie = movie.read_bytes()
        cls.size = len(cls.server.movie)
        cls.url = f"http://127.0.0.1:{cls.server.server_port}{TARGET}"
        cls.addClassCleanup(cls.server.server_close)
        Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.addClassCleanup(cls.server.shutdown)

    def run_tool(self, binary, *args, fault=None, url=None, token="loopback-fixture", success=True):
        self.server.reads = []
        self.server.paths = []
        self.server.fault = fault
        result = subprocess.run(
            [binary, url or self.url, str(self.size), *args],
            input=token + "\n", capture_output=True, text=True, timeout=20,
        )
        self.assertEqual(result.returncode, 0 if success else 1, result.stdout + result.stderr)
        self.assertNotIn("loopback-fixture", result.stdout + result.stderr)
        self.assertEqual(self.server.paths, [TARGET] * len(self.server.reads))
        if not success:
            self.assertIn("Playback proof failed", result.stderr)
        return result

    def test_traffic_and_page_eviction(self):
        print(self.run_tool(self.checks, "ranges").stdout.strip())
        self.assertEqual(self.server.reads, [])

    def check_traffic(self, report):
        reads = self.server.reads
        total = sum(end - start + 1 for start, end in reads)
        upper = unique = 0
        for start, end in sorted(reads):
            unique += max(0, end + 1 - max(upper, start))
            upper = max(upper, end + 1)
        self.assertEqual(report["rangeRequests"], len(reads))
        self.assertEqual(report["bytesRequested"], total)
        self.assertEqual(report["bytesReceived"], total)
        self.assertEqual(report["verifiedBytes"], total)
        self.assertEqual(report["uniqueBytes"], unique)
        self.assertEqual(report["repeatedBytes"], total - unique)
        self.assertEqual(report["unverifiedBytes"], 0)
        return total

    def test_random_decode(self):
        times = [67.5, 2, 34, 67.5]
        result = self.run_tool(self.proof, *map(str, times))
        report = json.loads(result.stdout)
        frames = report["frames"]
        self.assertEqual([frame["actualSeconds"] for frame in frames], times)
        self.assertTrue(all((frame["width"], frame["height"]) == (640, 360) for frame in frames))
        digests = [frame["thumbnailSHA256"] for frame in frames]
        self.assertEqual(len(set(digests)), 3)
        self.assertEqual(digests[0], digests[-1])
        self.assertEqual(frames[-2]["bytesReceived"], frames[-1]["bytesReceived"])
        reads = self.server.reads
        self.assertEqual(reads[0][0], 0)
        self.assertTrue(any(end == self.size - 1 for _, end in reads))
        self.assertTrue(any(self.size * 0.75 < start < self.size * 0.9 for start, _ in reads))
        total = self.check_traffic(report)
        self.assertLess(total, self.size // 5)
        print(f"Decoded {times} in {len(reads)} ranges, {total} of {self.size} bytes")

    def test_paused_open_seeks_then_play(self):
        for flags in ([], ["--astra-adaptive-scrub"]):
            with self.subTest(flags=flags):
                print(self.run_tool(self.checks, "play", *flags).stdout.strip())
                self.assertLess(sum(b - a + 1 for a, b in self.server.reads), self.size // 2)

    def test_frame_larger_than_request_limit(self):
        path = self.proof.parent / "large-frames.mp4"
        subprocess.run([
            "ffmpeg", "-loglevel", "error", "-nostdin", "-f", "lavfi",
            "-i", "testsrc2=size=1920x1080:rate=2:duration=6", "-an",
            "-vf", "noise=c0s=16:c0_seed=42:c0f=t+u", "-filter_threads", "1",
            "-c:v", "libx264", "-threads", "2", "-preset", "ultrafast", "-g", "1",
            "-qp", "5", "-pix_fmt", "yuv420p", "-movflags", "+faststart", path,
        ], check=True, timeout=60)
        self.addCleanup(setattr, self.server, "movie", self.server.movie)
        self.server.movie = path.read_bytes()
        self.size = len(self.server.movie)
        result = self.run_tool(self.proof, "4", "0", "2", "4")
        report = json.loads(result.stdout)
        sizes = [end - start + 1 for start, end in self.server.reads]
        self.assertEqual(max(sizes), 1 << 20)
        self.check_traffic(report)
        frames = report["frames"]
        self.assertEqual([f["actualSeconds"] for f in frames], [4, 0, 2, 4])
        self.assertEqual(frames[0]["thumbnailSHA256"], frames[-1]["thumbnailSHA256"])
        self.assertEqual(frames[-1]["bytesReceived"], frames[-2]["bytesReceived"])

    def test_cancel_during_response(self):
        print(self.run_tool(self.checks, "cancel", fault="slow").stdout.strip())
        self.assertEqual(len(self.server.reads), 1)

    def test_superseded_seek(self):
        print(self.run_tool(self.checks, "supersede", fault="supersede").stdout.strip())

    def test_reject_responses(self):
        for fault in ("redirect", "whole", "range", "total", "length", "encoding",
                      "missing", "weak", "changed", "short", "commit", "no-commit", "no-checksum", "corrupt"):
            with self.subTest(fault=fault):
                result = self.run_tool(self.proof, "2", fault=fault, success=False)
                self.assertEqual(len(self.server.reads), 2 if fault == "changed" else 1)
                if fault != "short":
                    count = PAGE if fault in ("changed", "corrupt") else 0
                    self.assertIn(f"received {count} bytes", result.stderr)
                    unverified = PAGE if fault == "corrupt" else 0
                    self.assertIn(f", {unverified} unverified", result.stderr)

    def test_reject_input_before_network(self):
        for url in [self.url.replace(REF, "main"), self.url + "&ref=" + REF,
                    self.url.replace("movie%2F", "..%2F"), self.url + "#fragment",
                    self.url.replace("127.0.0.1", "other@127.0.0.1"),
                    self.url.replace("127.0.0.1", "0.0.0.0")]:
            with self.subTest(url=url):
                self.run_tool(self.proof, "2", url=url, success=False)
                self.assertFalse(self.server.paths)


if __name__ == "__main__":
    unittest.main(verbosity=2)
