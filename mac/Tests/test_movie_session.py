"""Compare the desktop meter to a real gateway while previewing an interleaved H.264/AAC movie."""

import json
import os
import platform
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from test_workspace_api import ROOT, gateway


def coverage(ranges):
    end = covered = 0
    for start, length in sorted(ranges):
        covered += max(0, start + length - max(end, start))
        end = max(end, start + length)
    return covered


def encode_interleaved(run):
    # A real, closely interleaved AAC track. Silent fixtures do not exercise the audio scan.
    run(
        shutil.which("ffmpeg") or "ffmpeg", "-n", "-loglevel", "error", "-nostdin",
        "-f", "lavfi", "-i", "testsrc2=size=1920x1080:rate=30:duration=54",
        "-f", "lavfi", "-i", "anoisesrc=c=pink:d=54:r=48000:s=405:a=0.001",
        "-c:v", "libx264", "-preset", "ultrafast", "-threads:v", "3", "-pix_fmt", "yuv420p",
        "-b:v", "13360k", "-minrate", "13360k", "-maxrate", "13360k", "-bufsize", "6680k",
        "-g", "60", "-bf", "2", "-x264-params", "nal-hrd=cbr:force-cfr=1:scenecut=0",
        "-c:a", "aac", "-b:a", "128k", "-ac", "2", "-ar", "48000", "-t", "54",
        "-map_metadata", "-1", "master.mp4",
    )


@unittest.skipUnless(sys.platform == "darwin", "Requires macOS and AVFoundation")
class MovieSession(unittest.TestCase):
    def test_agent_to_player(self):
        with tempfile.TemporaryDirectory(prefix="astra-movie-") as folder:
            home = Path(folder)
            env = {
                "HOME": folder,
                "CFFIXED_USER_HOME": folder,
                "TMPDIR": folder,
                "PATH": os.environ["PATH"],
                "LANG": "en_US.UTF-8",
                "NO_PROXY": "127.0.0.1,localhost,::1",
            }

            def run(*args, token=None, settings=env, timeout=120):
                return subprocess.run(
                    args, cwd=home, check=True, env=settings, text=True, input=token,
                    stdout=subprocess.PIPE, timeout=timeout,
                ).stdout.strip()

            mac = HERE.parent
            run(
                "xcrun", "swiftc", "-parse-as-library", "-swift-version", "5", "-warnings-as-errors",
                "-target", f"{platform.machine()}-apple-macosx14.0",
                *sorted((mac / "Playback/Sources").glob("*.swift")),
                *(mac / f"App/{name}.swift" for name in ("Helpers", "R2Account", "FolderClient", "Offline", "Workspace", "WorkspaceAPI", "FileLink", "Preview")),
                HERE / "MovieSessionChecks.swift", "-o", home / "checks",
            )
            encode_interleaved(run)
            with gateway(home, env, max_upload=128 << 20) as port:
                url = f"http://127.0.0.1:{port}"
                auth = dict(env, ASTRA_URL=url, ASTRA_TOKEN_FILE=str(home / "tokens/agent.token"))
                cli = [sys.executable, "-IB", ROOT / "scripts/astra.py"]
                base = run(*cli, "head", settings=auth)
                commit = run(
                    sys.executable, "-IB", ROOT / "scripts/astra_video.py", "master.mp4",
                    "clips/test.mp4", "--base", base, settings=auth,
                )
                viewer = (home / "tokens/viewer.token").read_text().strip()
                observations = json.loads(run(home / "checks", url, commit, token=viewer + "\n", timeout=48))
                meter = json.loads(run(*cli, "meter", settings=auth))

            self.assertEqual(meter["whole_files"], 0)
            self.assertEqual(observations["original"], (home / "master.mp4").stat().st_size)
            records = [json.loads(line) for line in (home / "trace").read_text().splitlines() if line.startswith("{")]
            ranges = [(r["offset"], r["length"], r["size"]) for r in records if r.get("event") == "read"]
            self.assertTrue(ranges)
            self.assertEqual(len(ranges), meter["ranges"])
            self.assertTrue(all(0 < length <= 1 << 20 for _, length, _ in ranges))
            self.assertEqual(sum(length for _, length, _ in ranges), meter["file_bytes"])
            covered = {
                key: coverage((a, n) for a, n, size in ranges if size == observations[key])
                for key in ("original", "preview")
            }
            events = observations["observations"]
            returned = events[-1]
            self.assertEqual(returned["event"], "returned")
            self.assertEqual(events[-2]["event"], "preview")
            self.assertGreater(returned["repeated"], 0)
            for event in events:
                key = "preview" if event["event"] == "preview" else "original"
                self.assertEqual(event["measuredSize"], observations[key])
                self.assertLessEqual(event["unique"], event["measuredSize"])
                self.assertLessEqual(event["received"], event["requested"])
                self.assertLessEqual(event["requested"], event["requests"] * (1 << 20))
                self.assertEqual(event["received"], event["verified"] + event["unverified"])
                self.assertEqual(
                    event["verified"], event["unique"] + event["otherUnique"] + event["repeated"]
                )
            self.assertEqual(returned["otherUnique"], events[-2]["unique"])
            self.assertGreaterEqual(returned["requests"], meter["ranges"])
            # A seek may abort a response that the server already counted. Bound
            # the resulting difference while checking the exact client identity.
            unique = returned["unique"] + events[-2]["unique"]
            self.assertEqual(unique + returned["repeated"] + returned["unverified"], returned["received"])
            self.assertLessEqual(returned["received"], meter["file_bytes"])
            self.assertLessEqual(meter["file_bytes"] - returned["received"], 2 << 20)
            for event, key in ((returned, "original"), (events[-2], "preview")):
                self.assertLessEqual(event["unique"], covered[key])
                self.assertLessEqual(covered[key] - event["unique"], 2 << 20)
            self.assertLess(meter["file_bytes"], observations["original"] // 2)
            print(json.dumps(dict(observations, gateway=meter, covered=covered), sort_keys=True))


if __name__ == "__main__":
    unittest.main(verbosity=2)
