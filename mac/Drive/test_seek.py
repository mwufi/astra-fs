"""Verify a real AVFoundation file:// seek through a cold native macOS drive.

Run "python3 -IB mac/Drive/test_seek.py --mount" on a Mac with Swift, FFmpeg,
ffprobe and libx264. The movie is a disposable, entirely synthetic silent Tide.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import platform
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
SCRIPTS = HERE.parents[1] / "scripts"
sys.path[:0] = [str(HERE), str(SCRIPTS), str(SCRIPTS / "media_lab"), str(HERE.parent / "Tests")]
import astra
import generate
import nfs
import verify
from filesystem import FileSystem
from test_workspace_api import gateway

LIVE = "--mount" in sys.argv and sys.platform == "darwin"
if "--mount" in sys.argv:
    sys.argv.remove("--mount")


@contextlib.contextmanager
def reader(home, origin, commit):
    token = (home / "tokens/viewer.token").read_text().strip()
    with (
        contextlib.closing(astra.Gateway.session(origin, token)) as api,
        contextlib.closing(FileSystem(api, commit, home / "journal")) as fs,
    ):
        # This sibling directory is outside any auto-cleaned temp tree.
        root = Path(tempfile.mkdtemp(prefix="astra-movie-drive-", dir="/private/tmp"))
        point = root / "Astra FS"
        point.mkdir(mode=0o700)
        volume = nfs.Volume(fs, writable=False)
        try:
            volume.mount(point)
            yield fs, point
        finally:
            volume.close()
            if nfs._mountinfo(point) is None:
                point.rmdir()
                root.rmdir()


@unittest.skipUnless(LIVE, "Run with --mount on macOS to test a native AVFoundation seek")
class MountedSeek(unittest.TestCase):
    def test_cold_h264_seek(self):
        with tempfile.TemporaryDirectory(prefix="astra-seek-", dir="/private/tmp") as folder:
            home = Path(folder)
            env = {
                "PATH": os.environ["PATH"],
                "HOME": folder,
                "CFFIXED_USER_HOME": folder,
                "TMPDIR": folder,
                "LANG": "en_US.UTF-8",
                "NO_PROXY": "127.0.0.1,localhost,::1",
            }

            def run(*command, settings=env):
                return subprocess.check_output(
                    command,
                    text=True,
                    cwd=home,
                    env=settings,
                    timeout=180,
                    stdin=subprocess.DEVNULL,
                    stderr=subprocess.PIPE,
                ).strip()

            source = home / "Tide.mp4"
            binary = home / "seek"
            run(
                "xcrun",
                "swiftc",
                "-parse-as-library",
                "-swift-version",
                "5",
                "-warnings-as-errors",
                "-target",
                f"{platform.machine()}-apple-macosx14.0",
                HERE / "Seek.swift",
                "-o",
                binary,
            )
            # Use the lab's bounded H.264 encoder and independently verify the
            # faststart index, frame locations, timestamps and five-frame GOPs.
            generate.encode(source, 84 << 20)
            boxes = generate.boxes(source)
            packets = generate.packets_for(source)
            size = source.stat().st_size
            self.assertTrue(84 << 20 <= size < 100 << 20)
            self.assertLessEqual(boxes[b"moov"][2], boxes[b"mdat"][0])
            frame = int(len(packets) * 0.9)
            if frame % generate.GOP == 0:
                frame += 1
            seconds = frame / verify.FPS
            packet = packets[frame]
            packet_offset = int(packet["pos"])
            self.assertGreater(packet_offset, size * 0.8)
            self.assertNotIn("K", packet["flags"])
            raw = verify.decode(source, frame)
            self.assertEqual(verify.frame_id(raw), frame)
            expected = hashlib.sha256(raw[: verify.WIDTH * verify.HEIGHT]).hexdigest()

            with gateway(home, env, max_upload=128 << 20) as port:
                url = f"http://127.0.0.1:{port}"
                writer = dict(env, ASTRA_URL=url, ASTRA_TOKEN_FILE=str(home / "tokens/agent.token"))
                cli = [sys.executable, "-IB", SCRIPTS / "astra.py"]
                commit = run(*cli, "push", source, "Tide.mp4", settings=writer)
                source.unlink()
                with reader(home, url, commit) as (fs, point):
                    self.assertEqual(fs.status()["received"], 0)
                    # No token or server information goes to this application.
                    result = json.loads(run(binary, point / "Tide.mp4", str(seconds)))
                    received = fs.status()["received"]
                meter = json.loads(run(*cli, "meter", settings=writer))

            self.assertEqual(result["size"], size)
            self.assertEqual(result["frame"], frame)
            self.assertAlmostEqual(result["requestedSeconds"], seconds, places=5)
            self.assertAlmostEqual(result["actualSeconds"], seconds, places=5)
            self.assertAlmostEqual(result["duration"], len(packets) / verify.FPS, places=5)
            self.assertEqual((result["width"], result["height"]), (verify.WIDTH, verify.HEIGHT))
            self.assertEqual(result["lumaSHA256"], expected)

            events = [
                json.loads(line)
                for line in (home / "trace").read_text().splitlines()
                if line.startswith("{")
            ]
            reads = [(row["offset"], row["length"]) for row in events if row.get("event") == "read"]
            self.assertTrue(reads)
            self.assertEqual(meter["whole_files"], 0)
            self.assertEqual(meter["ranges"], len(reads))
            self.assertEqual(sum(length for _, length in reads), received)
            self.assertEqual(meter["file_bytes"], received)
            self.assertTrue(all(0 < length <= 1 << 20 for _, length in reads))
            self.assertTrue(any(start == 0 for start, _ in reads))
            self.assertTrue(any(start <= packet_offset < start + length for start, length in reads))
            self.assertLess(received, size // 3)
            print(
                json.dumps(
                    dict(result, received=received, ranges=len(reads), packetOffset=packet_offset),
                    sort_keys=True,
                )
            )


if __name__ == "__main__":
    unittest.main(verbosity=2)
