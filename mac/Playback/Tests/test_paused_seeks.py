"""Run python3 -IB mac/Playback/Tests/test_paused_seeks.py on macOS with FFmpeg.

test_seek_on_ready seeks before Play in both MP4 layouts at 80 ms per GET.
For test_exact_seeks, ASTRA_PAUSED_MP4 optionally reuses a synthetic 20 s, 30 fps H.264 + AAC movie.
ASTRA_PAUSED_DELAY_MS delays each loopback GET. ASTRA_PAUSED_ADAPTIVE=1
enables the existing adaptive scrub flag. ASTRA_PAUSED_LUMA=1 also compares
the decoded luma of every seek, including repeats, with FFmpeg's software decode.
"""

import json
import mmap
import os
from pathlib import Path
import platform
import statistics
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import ThreadingHTTPServer

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from test_playback import Gateway, PAGE, PLAYBACK, TARGET

# Within a GOP, backwards, across GOPs, back to the first region and to zero.
FRAMES = [491, 499, 493, 89, 96, 491, 240, 286, 261, 89, 378, 402, 96, 491, 286, 0, 499, 89]


class SeekGateway(Gateway):
    def do_GET(self):
        if self.server.delay:
            time.sleep(self.server.delay)
        super().do_GET()


def make_movie(run, path):
    # Two-second GOPs, B-frames and interleaved AAC. Keep moov at EOF.
    run("ffmpeg", "-n", "-nostdin", "-loglevel", "error",
        "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=30:duration=20",
        "-f", "lavfi", "-i", "anoisesrc=c=pink:d=20:r=48000:s=405:a=0.001",
        "-c:v", "libx264", "-preset", "ultrafast", "-threads:v", "2", "-pix_fmt", "yuv420p",
        "-g", "60", "-bf", "2", "-b:v", "5000k", "-minrate", "5000k", "-maxrate", "5000k",
        "-bufsize", "2500k", "-x264-params", "nal-hrd=cbr:force-cfr=1:scenecut=0",
        "-c:a", "aac", "-b:a", "128k", "-ac", "2", "-ar", "48000", "-t", "20",
        "-map_metadata", "-1", path)


def reference_luma(run, movie, frames=FRAMES):
    # Decode in presentation order once, keeping only a digest per target.
    select = "+".join(f"eq(n\\,{n})" for n in sorted(set(frames)))
    hashes = run("ffmpeg", "-nostdin", "-v", "error", "-protocol_whitelist", "file",
                 "-threads:v", "2", "-i", movie, "-map", "0:v:0", "-filter_threads", "1",
                 "-vf", f"select={select},extractplanes=y", "-fps_mode", "passthrough",
                 "-enc_time_base", "1:30", "-threads:v", "1", "-f", "framehash", "-hash", "sha256", "-")
    result = {}
    for line in hashes.splitlines():
        if line and not line.startswith("#"):
            _, _, pts, _, _, digest = line.split(",")
            result[int(pts)] = digest.strip()
    return result


@unittest.skipUnless(sys.platform == "darwin", "Requires AVFoundation")
class PausedSeeks(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory(prefix="paused-")
        cls.addClassCleanup(temp.cleanup)
        cls.home = Path(temp.name).resolve()
        cls.binary = cls.home / "paused"
        cls.run_tool("xcrun", "--sdk", "macosx", "swiftc", "-swift-version", "5", "-O",
                     "-target", f"{platform.machine()}-apple-macosx14.0", "-warnings-as-errors",
                     *sorted((PLAYBACK / "Sources").glob("*.swift")), HERE / "PausedSeeks.swift", "-o", cls.binary)

    @classmethod
    def run_tool(cls, *args, token=None, timeout=90):
        env = dict(HOME=cls.home, CFFIXED_USER_HOME=cls.home, TMPDIR=cls.home, PATH=os.environ["PATH"],
                   CLANG_MODULE_CACHE_PATH=str(cls.home / "modules"), NO_PROXY="127.0.0.1")
        return subprocess.run(args, cwd=cls.home, env=env, check=True, timeout=timeout,
                              text=True, input=token, stdout=subprocess.PIPE).stdout

    def test_exact_seeks(self):
        delay = int(os.getenv("ASTRA_PAUSED_DELAY_MS", "0"))
        self.assertTrue(0 <= delay <= 100)
        if source := os.getenv("ASTRA_PAUSED_MP4"):
            movie = Path(source).resolve(strict=True)
        else:
            movie = self.home / "movie.mp4"
            make_movie(self.run_tool, movie)
        self.check_seeks(movie, FRAMES, delay, adaptive=os.getenv("ASTRA_PAUSED_ADAPTIVE") == "1",
                         check_luma=os.getenv("ASTRA_PAUSED_LUMA") == "1")

    def test_seek_on_ready(self):
        # Before playback, a progressive read can survive a seek and transfer the entire prefix.
        tail, front = self.home / "tail.mp4", self.home / "front.mp4"
        make_movie(self.run_tool, tail)
        self.run_tool("ffmpeg", "-n", "-nostdin", "-v", "error", "-protocol_whitelist", "file",
                      "-i", tail, "-map", "0", "-c", "copy", "-movflags", "+faststart", front)
        for movie, first_box in ((tail, b"mdat"), (front, b"moov")):
            with self.subTest(layout=movie.stem), movie.open("rb") as file:
                self.assertIn(first_box, file.read(64))
                self.check_seeks(movie, [491], 80, adaptive=False, check_luma=True, on_ready=True)

    def check_seeks(self, movie, frames, delay, *, adaptive, check_luma, on_ready=False):
        run = self.run_tool
        streams = json.loads(run("ffprobe", "-v", "error", "-protocol_whitelist", "file",
                                 "-show_entries", "stream=codec_name,avg_frame_rate,nb_frames",
                                 "-of", "json", movie))["streams"]
        self.assertCountEqual([s["codec_name"] for s in streams], ["h264", "aac"])
        video = next(s for s in streams if s["codec_name"] == "h264")
        self.assertEqual((video["avg_frame_rate"], video["nb_frames"]), ("30/1", "600"))

        with (movie.open("rb") as file, mmap.mmap(file.fileno(), 0, access=mmap.ACCESS_READ) as data,
              ThreadingHTTPServer(("127.0.0.1", 0), SeekGateway) as server):
            size = len(data)
            server.movie, server.paths, server.reads, server.fault = data, [], [], None
            server.delay = delay / 1000
            worker = threading.Thread(target=server.serve_forever, daemon=True)
            worker.start()
            try:
                url = f"http://127.0.0.1:{server.server_port}{TARGET}"
                flags = ["--astra-adaptive-scrub"] if adaptive else []
                if check_luma:
                    flags.append("--check-luma")
                if on_ready:
                    flags.append("--seek-on-ready")
                result = run(self.binary, url, str(size), ",".join(map(str, frames)), *flags,
                             token="loopback-fixture\n", timeout=15 if on_ready else 45)
            finally:
                server.shutdown()
                worker.join()
        if check_luma:
            reference = reference_luma(run, movie, frames)
        self.assertEqual(server.paths, [TARGET] * len(server.reads))
        samples = json.loads(result)
        previous = dict(received=0, requests=0)
        events = []
        seen = set()
        revisit_bytes = 0
        for sample in samples:
            delta = sample["received"] - previous["received"]
            requests = sample["requests"] - previous["requests"]
            events.append(dict(phase=sample["phase"], frame=sample["frame"],
                               ms=round(sample["ms"], 2), bytes=delta, requests=requests))
            if sample["phase"] == "seek":
                if check_luma:
                    events[-1]["luma_sha256"] = sample["luma_sha256"]
                if sample["frame"] in seen:
                    revisit_bytes += delta
                seen.add(sample["frame"])
            previous = sample
        seeks = [e for e in events if e["phase"] == "seek"]
        holds = [e for e in events if e["phase"] == "idle"]
        gateway_bytes = sum(end + 1 - start for start, end in server.reads)
        times = [e["ms"] for e in seeks]
        totals = {k: samples[-1][k] for k in ("requests", "requested", "received", "verified", "unique", "repeated")}
        print(json.dumps(dict(file_bytes=size, delay_ms=delay, adaptive=adaptive, events=events,
                              layout=movie.stem if on_ready else None,
                              seek_median_ms=statistics.median(times), seek_max_ms=max(times),
                              revisit_bytes=revisit_bytes, gateway_bytes=gateway_bytes, totals=totals)))
        self.assertEqual([s["frame"] for s in seeks], frames)
        self.assertEqual([s["frame"] for s in holds], frames if on_ready else [0, frames[0], frames[-1]])
        if on_ready:
            self.assertEqual([s["phase"] for s in samples], ["open", "seek", "settle", "idle"])
        if check_luma:
            self.assertEqual(set(reference), set(frames), "Unexpected FFmpeg frame timestamps")
            for index, seek in enumerate(seeks, 1):
                frame = seek["frame"]
                with self.subTest(seek=index, frame=frame):
                    self.assertEqual(seek["luma_sha256"], reference[frame],
                                     "AVFoundation 420v luma differs from FFmpeg")
        for hold in holds:
            self.assertGreaterEqual(hold["ms"], 2000)
            self.assertEqual((hold["bytes"], hold["requests"]), (0, 0))
        # One response of slack across all repeated seeks. Count opening and
        # the first seek together, including reads after the frame arrived.
        self.assertLessEqual(revisit_bytes, 8 * PAGE)
        first_hold = next(s for s in samples if s["phase"] == "idle" and s["frame"] == frames[0])
        self.assertLess(first_hold["received"], size // 8)
        if on_ready:
            # Include the seek completion callback, even if the pixel buffer was ready immediately.
            self.assertLess(seeks[0]["ms"], 5000)
        self.assertLess(gateway_bytes, size // 2)
        self.assertGreater(gateway_bytes, 0)
        self.assertLessEqual(max(b + 1 - a for a, b in server.reads), 8 * PAGE)
        upper = unique = 0
        for start, end in sorted(server.reads):
            unique += max(0, end + 1 - max(start, upper))
            upper = max(upper, end + 1)
        self.assertEqual(totals["requests"], len(server.reads))
        self.assertEqual(totals["requested"], gateway_bytes)
        self.assertEqual(totals["received"], gateway_bytes)
        self.assertEqual(totals["verified"], gateway_bytes)
        self.assertEqual(totals["unique"], unique)
        self.assertEqual(totals["repeated"], gateway_bytes - unique)


if __name__ == "__main__":
    unittest.main()
