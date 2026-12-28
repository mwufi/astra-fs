"""Local end-to-end checks. Keep all media in a disposable test-results directory."""

import hashlib
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

LAB = Path(__file__).resolve().parent
sys.path.insert(0, str(LAB))
from generate import boxes
from verify import decode

OUTPUT = LAB.parents[1] / "test-results"


def run(script, *args, success=True):
    result = subprocess.run(
        [sys.executable, LAB / script, *args],
        check=False,
        text=True,
        capture_output=True,
        timeout=60,
    )
    if success != (result.returncode == 0):
        raise AssertionError(result.stdout + result.stderr)
    return json.loads(result.stdout) if success else result.stderr


class MediaTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        OUTPUT.mkdir(exist_ok=True)
        work = tempfile.TemporaryDirectory(dir=OUTPUT, prefix="tide-")
        cls.addClassCleanup(work.cleanup)
        cls.work = Path(work.name)
        cls.movie = cls.work / "first.mp4"
        cls.manifest = cls.work / "proof.json"
        run("generate.py", cls.movie, "--mib", "8", "--manifest", cls.manifest)
        cls.proof = json.loads(cls.manifest.read_text())

    def test_provider_reference(self):
        sample = next(s for s in self.proof["samples"] if s["name"] == "late")
        start = sample["keyframe_offset"] & ~4095
        with self.movie.open("rb") as stream:
            stream.seek(start)
            page = stream.read(4096)
        self.assertEqual(
            self.proof["provider_page"],
            {"offset": start, "length": len(page), "sha256": hashlib.sha256(page).hexdigest()},
        )

    def test_repeat(self):
        second = self.work / "second.mp4"
        run("generate.py", second, "--mib", "8")
        self.assertEqual(
            self.proof, json.loads(second.with_suffix(".json").read_text())
        )
        self.assertIn("unused", run("generate.py", second, "--mib", "8", success=False))

    def test_sample(self):
        movie = self.work / "sample.mp4"
        result = run("sample.py", movie)
        self.assertLess(result["file_bytes"], 5 << 20)
        boxes(movie)
        fields = "stream=codec_name,nb_frames,duration:packet=pts_time,flags"
        cmd = ["ffprobe", "-v", "error", "-show_entries", fields, "-of", "json", movie]
        probe = json.loads(subprocess.check_output(cmd, timeout=30))
        (video,) = probe["streams"]
        self.assertEqual(video["codec_name"], "h264")
        self.assertEqual(int(video["nb_frames"]), 600)
        self.assertEqual(float(video["duration"]), 24)
        keys = [float(p["pts_time"]) for p in probe["packets"] if "K" in p["flags"]]
        self.assertEqual(keys, list(range(24)))
        indices = [0, 157, 344, 599]
        seeks = [decode(movie, index) for index in indices]
        self.assertEqual(len(set(seeks)), len(indices))
        self.assertTrue(b"".join(seeks) == decode(movie, indices))

    def test_source(self):
        proof = self.proof
        self.assertGreaterEqual(proof["video_bytes"], 8 << 20)
        self.assertLess(proof["video_bytes"], proof["packet_bytes"])
        self.assertLess(proof["packet_bytes"], proof["file_bytes"])
        self.assertLess(proof["moov_offset"], proof["mdat_offset"])
        self.assertGreaterEqual(proof["samples"][2]["keyframe_offset"], 8 << 20)
        result = run("verify.py", self.manifest, self.movie, "--hash")
        self.assertTrue(result["full_hash"])
        self.assertEqual(len(result["verified"]), 4)
        bad = json.loads(self.manifest.read_text())
        bad["samples"][2]["yuv420p_sha256"] = bad["samples"][0]["yuv420p_sha256"]
        path = self.work / "bad.json"
        path.write_text(json.dumps(bad))
        message = run("verify.py", path, self.movie, "--sample", "late", success=False)
        self.assertIn("pixel mismatch", message)

    def test_playback(self):
        late = self.proof["samples"][2]
        rgb = late["center_rgb"]
        frame = {
            "requestedSeconds": late["seconds"],
            "actualSeconds": late["seconds"],
            "width": 640,
            "height": 360,
            "centerRGB": [abs(r - 20) for r in rgb],
        }
        path = self.work / "playback.json"

        def compare(**changes):
            frames = [dict(frame, **changes)]
            path.write_text(
                json.dumps({"size": self.proof["file_bytes"], "frames": frames})
            )
            return run(
                "verify.py",
                self.manifest,
                "--playback",
                path,
                "--sample",
                "late",
                success=not changes,
            )

        self.assertEqual(compare()["verified"][0]["name"], "late")
        self.assertIn("RGB", compare(centerRGB=[0, 0, 0]))
        self.assertIn("actualSeconds", compare(actualSeconds=late["seconds"] - 0.04))
        self.assertIn("size", compare(width=641))


if __name__ == "__main__":
    unittest.main()
