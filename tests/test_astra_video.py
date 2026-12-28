"""Encode real MP4s and publish them through an isolated Astra gateway."""

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from itertools import groupby
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scripts import astra, astra_auth, astra_gateway, astra_video

REMOTE = "renders/Shot + 4 #1.mp4"


def sample(movie, dimensions, audio=False):
    cmd = ["ffmpeg", "-v", "error", "-nostdin", "-n"]
    cmd += ["-f", "lavfi", "-i", f"testsrc2=s={dimensions}:r=25:d=2.2"]
    if audio:
        cmd += ["-f", "lavfi", "-i", "anullsrc=cl=mono:r=44100:d=2.2", "-c:a", "aac"]
    cmd += ["-c:v", "libx264", "-threads:v", "2", "-preset", "ultrafast", movie]
    subprocess.run(cmd, check=True, timeout=30)


class Video(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.source = self.root / "original.mp4"
        self.preview = self.root / "preview.mp4"

    def probe(self):
        data = self.preview.read_bytes()
        self.assertLess(data.index(b"moov"), data.index(b"mdat"))
        return json.loads(
            subprocess.check_output(
                [
                    "ffprobe",
                    "-v",
                    "error",
                    "-show_streams",
                    "-show_packets",
                    "-of",
                    "json",
                    self.preview,
                ],
                timeout=30,
            )
        )

    def inspect(self, size, audio=False):
        info = self.probe()
        streams = info["streams"]
        self.assertEqual([s["codec_name"] for s in streams], ["h264", "aac"] if audio else ["h264"])
        if audio:
            self.assertEqual(streams[1]["channels"], 2)
        video = streams[0]
        self.assertEqual((video["width"], video["height"]), size)
        self.assertEqual(video["pix_fmt"], "yuv420p")
        self.assertEqual((video["avg_frame_rate"], video["nb_frames"]), ("25/1", "55"))
        keys = [
            float(p["pts_time"])
            for p in info["packets"]
            if p["codec_type"] == "video" and "K" in p["flags"]
        ]
        self.assertEqual(keys, [0, 1, 2])
        self.assertLess(int(video["bit_rate"]), 1_900_000)

    def gateway(self):
        auth = str(self.root / "auth.json")
        tokens = str(self.root / "tokens")
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(
                astra_auth.main(["init", "--auth-file", auth, "--output-dir", tokens]), 0
            )
            self.assertEqual(
                astra_auth.main(
                    [
                        "add",
                        "--name",
                        "worker",
                        "--branch",
                        "shots",
                        "--subtree",
                        "renders",
                        "--allow-fork",
                        "--output-dir",
                        tokens,
                        "--auth-file",
                        auth,
                    ]
                ),
                0,
            )
        backend = ["--bin", os.environ["DRIFT_BIN"]] if os.getenv("DRIFT_BIN") else ["--reference"]
        args = astra_gateway.options(
            backend
            + [
                "--init",
                "--store",
                str(self.root / "objects"),
                "--auth-file",
                auth,
                "--state",
                str(self.root / "state"),
                "--port",
                "0",
            ]
        )
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        self.server = stack.enter_context(astra_gateway.serve(args))
        thread = threading.Thread(target=self.server.serve_forever, args=(0.02,))
        thread.start()
        stack.callback(thread.join, 5)
        stack.callback(self.server.shutdown)
        self.base = self.cli("head", "main").decode().strip()
        self.cli("fork", "shots", "--base", self.base)
        self.args = [self.source, REMOTE, "--base", self.base, "-m", "Render Tide"]

    def invoke(self, *args, video=False, actor="worker", status=0):
        env = {
            "PATH": os.environ["PATH"],
            "TMPDIR": str(self.root),
            "ASTRA_URL": f"http://127.0.0.1:{self.server.server_port}",
            "ASTRA_TOKEN_FILE": str(self.root / "tokens" / (actor + ".token")),
            "ASTRA_BRANCH": "shots",
        }
        script = ROOT / "scripts" / ("astra_video.py" if video else "astra.py")
        result = subprocess.run(
            [sys.executable, "-I", "-B", script, *args],
            cwd=self.root,
            env=env,
            capture_output=True,
            timeout=90,
            check=False,
        )
        self.assertEqual(result.returncode, status, (result.stdout[:200], result.stderr))
        self.assertNotIn(b"Traceback", result.stderr)
        if video:
            if status == 0:
                self.assertRegex(result.stdout, rb"\A[a-f0-9]{64}\n\Z")
            else:
                self.assertEqual(result.stdout, b"")
            self.assertEqual(list(self.root.glob("astra-video-*")), [])
        return result

    def cli(self, *args):
        return self.invoke(*args).stdout

    def meter(self):
        return json.loads(self.cli("meter"))["upload_bytes"]

    def test_isolated_script_reports_missing_or_outdated_sibling(self):
        script = self.root / "astra_video.py"
        script.write_bytes((ROOT / "scripts" / script.name).read_bytes())
        for expected in (b"place astra.py beside", b"same revision"):
            result = subprocess.run(
                [sys.executable, "-I", "-B", script, "--help"],
                cwd=self.root,
                capture_output=True,
                timeout=15,
                check=False,
            )
            self.assertEqual(result.returncode, 1)
            self.assertIn(expected, result.stderr)
            self.assertNotIn(b"Traceback", result.stderr)
            (self.root / "astra.py").write_text("# Old client without --base-from\n")

    def test_attach_to_existing_original_and_repeat_both_receipts(self):
        sample(self.source, "1920x1080", audio=True)
        self.gateway()
        original = self.cli("push", *self.args).decode().strip()
        self.assertEqual(self.meter(), self.source.stat().st_size)
        publication = self.invoke(*self.args, video=True)
        self.assertIn(f"original commit {original}".encode(), publication.stderr)
        pin = publication.stdout.decode().strip()
        self.assertNotEqual(pin, original)
        tree = json.loads(self.cli("ls", "--ref", pin))
        entries = {e["path"]: e for e in tree["entries"]}
        preview = f"renders/.astra-previews/{entries[REMOTE]['content_id']}.mp4"
        self.assertEqual(self.cli("get", REMOTE, "--ref", pin), self.source.read_bytes())
        self.preview.write_bytes(self.cli("get", preview, "--ref", pin))
        self.inspect((1280, 720), audio=True)
        self.assertEqual(self.invoke(*self.args, video=True).stdout, publication.stdout)
        self.assertEqual(self.meter(), self.source.stat().st_size + self.preview.stat().st_size)
        history = json.loads(self.cli("log"))["commits"]
        self.assertEqual([item["id"] for item in history], [pin, original, self.base])
        self.assertEqual(self.cli("head", "main").decode().strip(), self.base)

    def test_publish_from_clone_reuses_receipts_and_rejects_stale_or_foreign_pin(self):
        sample(self.source, "320x240")
        self.gateway()
        self.cli("clone", "job")
        args = [self.source, REMOTE, "--base-from", "job", "-m", "Render Tide"]
        self.invoke(*args[:2], video=True, status=2)
        self.invoke(*args, "--base", self.base, video=True, status=2)
        pin = self.invoke(*args, video=True).stdout
        uploaded = self.meter()
        self.assertEqual(self.invoke(*self.args, video=True).stdout, pin)
        self.assertEqual(self.invoke(*args, video=True).stdout, pin)
        self.invoke(*args[:-1], "Different render", video=True, status=3)
        clone = self.root / "job" / ".astra.json"
        metadata = json.loads(clone.read_bytes())
        clone.write_text(json.dumps(dict(metadata, origin="https://other.invalid")))
        failure = self.invoke(*args, video=True, status=1)
        self.assertIn(b"different gateway than this clone", failure.stderr)
        self.assertNotIn(b"encoded", failure.stderr)
        self.assertEqual(self.meter(), uploaded)
        self.assertEqual(self.cli("head"), pin)
        self.assertEqual(len(json.loads(self.cli("log"))["commits"]), 3)

    def test_partial_publication_resumes_at_exact_source_pin(self):
        sample(self.source, "320x240")
        self.gateway()
        tree = self.server.origin.tree

        def old_gateway(ref):
            reply = tree(ref)
            for entry in reply["entries"]:
                entry.pop("content_id", None)
            return reply

        with patch.object(self.server.origin, "tree", old_gateway):
            failed = self.invoke(*self.args, video=True, status=1)
        original = self.cli("head").decode().strip()
        self.assertNotEqual(self.base, original)
        self.assertIn(f"original commit {original}".encode(), failed.stderr)
        self.assertEqual(self.meter(), self.source.stat().st_size)
        self.invoke(*self.args, video=True)
        self.assertEqual(len(json.loads(self.cli("log"))["commits"]), 3)

    def test_mutation_between_publications_and_stale_base(self):
        sample(self.source, "320x240")
        self.gateway()
        tree = self.server.origin.tree

        def change(ref):
            self.source.write_bytes(b"changed")
            return tree(ref)

        with patch.object(self.server.origin, "tree", change):
            failure = self.invoke(*self.args, video=True, status=1)
        self.assertIn(b"source changed", failure.stderr)
        self.assertEqual(len(json.loads(self.cli("log"))["commits"]), 2)
        self.source.unlink()
        sample(self.source, "160x120")
        self.invoke(*self.args, video=True, status=3)
        self.assertEqual(len(json.loads(self.cli("log"))["commits"]), 2)

    def test_reject_playlist_symlink_and_read_only_token_without_upload(self):
        self.gateway()
        self.source.write_text("#EXTM3U\n#EXTINF:1,\nfile:other.mp4\n")
        self.invoke(*self.args, video=True, status=1)
        self.source.unlink()
        self.source.symlink_to(self.root / "tokens/worker.token")
        self.invoke(*self.args, video=True, status=1)
        self.invoke(*self.args, video=True, actor="viewer", status=1)
        self.assertEqual(self.meter(), 0)
        self.assertEqual(self.cli("head").decode().strip(), self.base)

    def test_audio_read_ahead_uses_few_runs_without_changing_sample_times(self):
        # 9.6 seconds is exactly 240 video frames and 450 complete AAC frames.
        cmd = ["ffmpeg", "-v", "error", "-nostdin", "-n"]
        cmd += ["-f", "lavfi", "-i", "testsrc2=s=320x240:r=25:d=9.6"]
        cmd += ["-f", "lavfi", "-i", "anoisesrc=c=pink:r=48000:d=9.6:s=405:a=0.001"]
        cmd += ["-c:a", "aac", "-c:v", "libx264", "-threads:v", "1", "-preset", "ultrafast"]
        subprocess.run([*cmd, self.source], check=True, timeout=30)
        with self.source.open("rb") as stream:
            astra_video.encode(stream, self.preview)
        info = self.probe()
        video, audio = info["streams"]
        self.assertEqual((video["codec_name"], audio["codec_name"]), ("h264", "aac"))
        self.assertEqual(audio["time_base"], "1/48000")
        self.assertGreater(int(audio["bit_rate"]), 30_000)
        for track in (video, audio):
            self.assertEqual((float(track["start_time"]), float(track["duration"])), (0, 9.6))

        packets = sorted(info["packets"], key=lambda p: int(p["pos"]))
        picture = [p for p in packets if p["codec_type"] == "video"]
        samples = [p["pts"] for p in packets if p["codec_type"] == "audio" and p["pts"] >= 0]
        self.assertEqual(samples, list(range(0, 460800, 1024)))
        self.assertEqual(
            sorted(float(p["pts_time"]) for p in picture), [n / 25 for n in range(240)]
        )
        self.assertEqual(
            [float(p["pts_time"]) for p in picture if "K" in p["flags"]], list(range(10))
        )
        # Inspect physical offsets. The default MP4 layout scatters AAC between ~240 pictures.
        runs = [
            (kind, sum(int(p["size"]) for p in rows))
            for kind, rows in groupby(packets, key=lambda p: p["codec_type"])
        ]
        self.assertIn(sum(kind == "audio" for kind, _ in runs), (3, 4))
        self.assertLess(max(length for _, length in runs), 1 << 20)

    def test_silent_portrait_and_small_sources_keep_frame_rate(self):
        for dimensions, expected in (
            ("1080x1920", (720, 1280)),
            ("320x240", (320, 240)),
            ("240x320", (240, 320)),
            ("1024x1024", (720, 720)),
        ):
            with self.subTest(dimensions=dimensions):
                sample(self.source, dimensions)
                with self.source.open("rb") as stream:
                    astra_video.encode(stream, self.preview)
                self.inspect(expected)
                self.source.unlink()
                self.preview.unlink()

    def test_rotated_mov_uses_display_orientation(self):
        sample(self.source, "1920x1080")
        portrait = self.root / "rotated.mov"
        subprocess.run(
            [
                "ffmpeg",
                "-v",
                "error",
                "-nostdin",
                "-display_rotation:v:0",
                "90",
                "-i",
                self.source,
                "-c",
                "copy",
                portrait,
            ],
            check=True,
            timeout=30,
        )
        with portrait.open("rb") as stream:
            astra_video.encode(stream, self.preview)
        self.inspect((720, 1280))

    def test_preview_path_at_root_and_under_subdirectories(self):
        identity = "d" * 64
        for prefix in ("", "renders/", "before/and after/"):
            self.assertEqual(
                astra_video.preview_path(prefix + "movie.mov", identity),
                f"{prefix}.astra-previews/{identity}.mp4",
            )
        for malformed in ("../outside", "0" * 63, "A" * 64, None):
            with self.assertRaises(astra.Error):
                astra_video.preview_path("movie.mov", malformed)


if __name__ == "__main__":
    unittest.main()
