"""Headless MovieSession startup and sustained playback at 80 ms per HTTP request.

python3 -IB mac/Tests/test_playback_latency.py
python3 -IB mac/Tests/test_playback_latency.py --baseline [--movie /path/to/synthetic.mp4]

The default run creates a 20 s H.264/AAC fixture. Play begins at the first ready
update. The byte gate includes startup and repeated response bodies received by
the loader through five seconds of media time. --baseline reports performance
violations without failing on them. Incomplete playback or bad data always fails.
"""

import argparse
import hashlib
import json
import os
import platform
import re
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
PIN = "a" * 64
ETAG = '"' + hashlib.sha256(PIN.encode() + b"\0movie.mp4").hexdigest() + '"'
RTT_MS = 80
MOVIE = None
BASELINE = False


class Gateway(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 10

    def log_message(self, *args):
        pass

    def handle(self):
        try:
            super().handle()
        except (ConnectionResetError, BrokenPipeError):
            pass  # Closing the player can cancel read-ahead or an idle connection.

    def do_GET(self):
        match = re.fullmatch(r"bytes=(\d+)-(\d+)", self.headers.get("Range", ""))
        if (not match or self.path != f"/v1/file?path=movie.mp4&ref={PIN}"
                or self.headers.get("Authorization") != "Bearer astra_v1_" + "1" * 64
                or self.headers.get("Accept-Encoding") != "identity"
                or self.headers.get("If-Match") not in (None, ETAG)):
            self.server.invalid.set()
            return self.send_error(400)
        start, end = map(int, match.groups())
        if not (0 <= start <= end < self.server.size and end - start < 8 << 20):
            self.server.invalid.set()
            return self.send_error(416)

        # Each concurrent request pays its own delay. No bandwidth cap or disk copy.
        time.sleep(RTT_MS / 1000)
        body = os.pread(self.server.fd, end - start + 1, start)
        self.server.responses.append(len(body))
        self.send_response(206)
        self.send_header("Content-Type", "video/mp4")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Content-Range", f"bytes {start}-{end}/{self.server.size}")
        self.send_header("ETag", ETAG)
        self.send_header("X-Astra-Commit", PIN)
        self.send_header("X-Astra-SHA256", hashlib.sha256(body).hexdigest())
        self.end_headers()
        self.wfile.write(body)


def encode(run):
    run(
        "ffmpeg", "-n", "-loglevel", "error", "-nostdin",
        "-f", "lavfi", "-i", "testsrc2=size=1920x1080:rate=30:duration=20",
        "-f", "lavfi", "-i", "anoisesrc=c=pink:d=20:r=48000:s=405:a=0.001",
        "-c:v", "libx264", "-preset", "ultrafast", "-threads:v", "3", "-pix_fmt", "yuv420p",
        "-b:v", "28480k", "-minrate", "28480k", "-maxrate", "28480k", "-bufsize", "14240k",
        "-g", "60", "-bf", "2", "-x264-params", "nal-hrd=cbr:force-cfr=1:scenecut=0",
        "-c:a", "aac", "-b:a", "128k", "-ac", "2", "-ar", "48000", "-t", "20",
        "-map_metadata", "-1", "movie.mp4",
    )


def measure(run, movie):
    with movie.open("rb") as stream, ThreadingHTTPServer(("127.0.0.1", 0), Gateway) as server:
        # Keep the fixture open until any cancelled, delayed requests have ended.
        server.daemon_threads = False
        server.fd = stream.fileno()
        server.size = os.fstat(server.fd).st_size
        server.invalid = threading.Event()
        server.responses = []
        thread = threading.Thread(target=server.serve_forever, args=(0.02,))
        thread.start()
        try:
            report = json.loads(run("./checks", str(server.server_port), str(server.size), timeout=85))
        finally:
            server.shutdown()
            thread.join()
    if server.invalid.is_set():
        raise AssertionError("Invalid range or fixture request")
    return dict(report, file_bytes=server.size, rtt_ms=RTT_MS,
                gateway_prepared_bytes=sum(server.responses), gateway_ranges=len(server.responses))


def violations(report):
    issues = []
    if report["first_move"]["after_play_s"] > 2:
        issues.append("first advance took over 2 s after Play")
    if report["max_freeze_s"] > 1:
        issues.append("mid-play freeze exceeded 1 s")
    if report["five_seconds"]["received_bytes"] * 5 > report["file_bytes"] * 4:
        issues.append("received over 80% of file size by 5 s")
    return issues


@unittest.skipUnless(sys.platform == "darwin", "Requires macOS and AVFoundation")
class PlaybackLatency(unittest.TestCase):
    def test_playback_latency(self):
        with tempfile.TemporaryDirectory(prefix="astra-playback-") as folder:
            home = Path(folder)
            env = dict(HOME=folder, CFFIXED_USER_HOME=folder, TMPDIR=folder, PATH=os.environ["PATH"],
                       LANG="en_US.UTF-8", NO_PROXY="127.0.0.1,localhost,::1")

            def run(*args, timeout=120):
                return subprocess.run(args, cwd=home, env=env, check=True, text=True,
                                      stdout=subprocess.PIPE, timeout=timeout).stdout

            mac = HERE.parent
            with tempfile.TemporaryDirectory(dir=home) as modules:
                run(
                    "xcrun", "swiftc", "-parse-as-library", "-swift-version", "5", "-warnings-as-errors",
                    "-target", f"{platform.machine()}-apple-macosx14.0", "-whole-module-optimization",
                    "-module-cache-path", modules,
                    *sorted((mac / "Playback/Sources").glob("*.swift")),
                    *(mac / f"App/{name}.swift" for name in ("Helpers", "R2Account", "FolderClient",
                                                             "Offline", "Workspace", "WorkspaceAPI",
                                                             "FileLink", "Preview")),
                    HERE / "PlaybackLatencyChecks.swift", "-o", home / "checks",
                )
            if MOVIE is None:
                encode(run)
            report = measure(run, MOVIE or home / "movie.mp4")

        issues = violations(report)
        print(json.dumps(dict(report, violations=issues, baseline=BASELINE), sort_keys=True), flush=True)
        self.assertGreaterEqual(report["five_seconds"]["playhead_s"], 5)
        self.assertGreater(report["first_move"]["playhead_s"], 0)
        first = report["first_move"]["received_bytes"]
        end = report["five_seconds"]["received_bytes"]
        self.assertTrue(0 < report["bytes_before_play"] <= first <= end <= report["gateway_prepared_bytes"])
        for key in ("first_move", "five_seconds"):
            event = report[key]
            self.assertTrue(0 < event["unique_bytes"] <= event["verified_bytes"]
                            <= event["received_bytes"] <= event["requested_bytes"])
        if issues and not BASELINE:
            self.fail("; ".join(issues))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--baseline", action="store_true", help="report slow playback without failing")
    parser.add_argument("--movie", type=Path, help="reuse an existing synthetic 20 s MP4")
    args, remaining = parser.parse_known_args()
    BASELINE, MOVIE = args.baseline, args.movie
    unittest.main(argv=[sys.argv[0], *remaining], verbosity=2)
