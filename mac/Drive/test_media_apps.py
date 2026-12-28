"""Measure native AVPlayer and Quick Look reads of one regular file on separate mounts.

Run "python3 -IB mac/Drive/test_media_apps.py --mount" on a Mac with Swift,
FFmpeg, libx264 and AAC. Only the parent process gets gateway credentials.
"""

from __future__ import annotations

import hashlib
import json
import os
import platform
import select
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent / "Tests")]
from test_movie_session import coverage, encode_interleaved
from test_seek import LIVE, SCRIPTS, reader
from test_workspace_api import gateway


def observe(home, env, path, mode, fs):
    events = []
    # Use unbuffered lines to ensure select sees even back-to-back reports.
    with subprocess.Popen(
        [home / "media-reader", path, mode], env=env, cwd=home, bufsize=0,
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
    ) as proc:
        try:
            while True:
                if not select.select([proc.stdout], [], [], 30)[0]:
                    raise TimeoutError(f"Timed out waiting for {mode}")
                line = proc.stdout.readline()
                if not line:
                    break
                events.append(dict(json.loads(line), received=fs.status()["received"]))
            if proc.wait(5) != 0:
                raise RuntimeError(f"Mac {mode} check failed")
        finally:
            if proc.poll() is None:
                proc.kill()
    return events


def reads(home):
    rows = (
        json.loads(line) for line in (home / "trace").read_text().splitlines()
        if line.startswith("{")
    )
    return [(row["offset"], row["length"]) for row in rows if row.get("event") == "read"]


@unittest.skipUnless(LIVE, "Run with --mount on macOS for AVPlayer and Quick Look")
class NativeMedia(unittest.TestCase):
    def test_mounted_movie(self):
        with tempfile.TemporaryDirectory(prefix="astra-readers-", dir="/private/tmp") as folder:
            home = Path(folder)
            env = {
                "HOME": folder, "CFFIXED_USER_HOME": folder, "TMPDIR": folder,
                "PATH": os.environ["PATH"], "LANG": "en_US.UTF-8", "NO_PROXY": "127.0.0.1,localhost",
            }

            def run(*args, settings=env):
                return subprocess.check_output(
                    args, cwd=home, env=settings, text=True, timeout=180, stdin=subprocess.DEVNULL,
                ).strip()

            run(
                "xcrun", "swiftc", "-parse-as-library", "-swift-version", "5", "-warnings-as-errors",
                "-target", f"{platform.machine()}-apple-macosx14.0",
                HERE / "MediaReader.swift", "-o", home / "media-reader",
            )
            encode_interleaved(run)
            original = home / "master.mp4"
            size = original.stat().st_size
            decoded = subprocess.check_output(
                [
                    "ffmpeg", "-loglevel", "error", "-nostdin", "-ss", "38", "-i", original,
                    "-frames:v", "1", "-pix_fmt", "yuv420p", "-f", "rawvideo", "-",
                ],
                cwd=home, env=env, timeout=30,
            )
            self.assertEqual(len(decoded), 1920 * 1080 * 3 // 2)
            expected = hashlib.sha256(decoded[:1920 * 1080]).hexdigest()
            result = {"source_bytes": size, "reference_luma_sha256": expected}
            with gateway(home, env, max_upload=128 << 20) as port:
                origin = f"http://127.0.0.1:{port}"
                writer = dict(env, ASTRA_URL=origin, ASTRA_TOKEN_FILE=str(home / "tokens/agent.token"))
                cli = [sys.executable, "-IB", SCRIPTS / "astra.py"]
                commit = run(*cli, "push", original, "sample.mp4", settings=writer)
                original.unlink()
                for mode in ("player", "thumbnail"):
                    skip = len(reads(home))
                    with reader(home, origin, commit) as (fs, point):
                        self.assertEqual(fs.status()["received"], 0)
                        events = observe(home, env, point / "sample.mp4", mode, fs)
                        # Include delayed reads and allow the OS preview service to release handles.
                        time.sleep(2)
                        received = fs.status()["received"]
                    ranges = reads(home)[skip:]
                    self.assertTrue(ranges)
                    self.assertTrue(all(0 < n <= 1 << 20 for _, n in ranges))
                    self.assertEqual(received, sum(n for _, n in ranges))
                    self.assertLess(received, size // 2)
                    if mode == "player":
                        self.assertEqual([e["event"] for e in events], ["open", "seek", "play"])
                        self.assertEqual(events[1]["time"], 38)
                        self.assertEqual(events[1]["lumaSHA256"], expected)
                        self.assertGreaterEqual(events[2]["time"], 40)
                    else:
                        self.assertEqual([e["event"] for e in events], ["thumbnail"])
                        self.assertGreater(events[0]["width"], 0)
                        self.assertGreater(events[0]["height"], 0)
                    result[mode] = {
                        "events": events, "requests": len(ranges),
                        "unique": coverage(ranges), "received": received,
                    }
                meter = json.loads(run(*cli, "meter", settings=writer))
                self.assertEqual(meter["whole_files"], 0)
                self.assertEqual(meter["ranges"], len(reads(home)))
                self.assertEqual(meter["file_bytes"], sum(n for _, n in reads(home)))
                print(json.dumps(dict(result, gateway=meter), sort_keys=True))


if __name__ == "__main__":
    unittest.main(verbosity=2)
