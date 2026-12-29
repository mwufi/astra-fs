"""Offline checks for the frame reuse benchmark. Set DRIFT_BIN for the real gateway."""

import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent))
import bench_reuse_frames as bench


class ReuseFrames(unittest.TestCase):
    def test_count_only_pack_payload_during_the_read_and_reject_stale_bytes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "packs").mkdir()
            (root / "packs/data").write_bytes(b"abcd")
            (root / "metadata").write_bytes(b"other")
            sdk = bench.MemorySDK(root)
        store = bench.FixtureStore(bench.BUCKET, bench.PREFIX, client=sdk)
        store.get("packs/data")  # outside the measured read

        def fetch(pin, path, stream, size, start, length):
            store.get("metadata")
            stream.write(store.get("packs/data", start, length))

        api = SimpleNamespace(read=fetch)
        counts = bench.read(api, sdk, ("pin", "file", b"abcd"), 1, 2)
        self.assertEqual(counts, dict(pack_gets=1, pack_bytes=2))
        with self.assertRaisesRegex(AssertionError, "wrong bytes"):
            bench.read(api, sdk, ("new", "file", b"abXd"), 1, 2)

    @unittest.skipUnless(os.getenv("DRIFT_BIN"), "set DRIFT_BIN to exercise Blood")
    def test_full_frame_and_small_range(self):
        binary = Path(os.environ["DRIFT_BIN"]).resolve(strict=True)
        for length in (bench.FRAME, bench.EDIT):
            with self.subTest(length=length):
                report = bench.measure(binary, length)
                self.assertEqual(report["read_bytes"], length)
                self.assertEqual(set(report["cases"]), {
                    "unrelated", "rename", "copy", "repacked_copy", "replace",
                    "edit_outside", "edit_inside",
                })
                for name, steps in report["cases"].items():
                    self.assertEqual(steps["original"]["pack_gets"], 1)
                    for step in ("shared", "child_shared", "original_again"):
                        self.assertEqual(steps[step], dict(pack_gets=0, pack_bytes=0))
                    if name in ("replace", "edit_inside"):
                        self.assertGreater(steps["child"]["pack_bytes"], 0)
                    else:
                        self.assertEqual(steps["child"], dict(pack_gets=0, pack_bytes=0))
                    self.assertEqual(list(steps), [
                        "original", "shared", "child", "child_shared", "original_again",
                    ])
                    for counts in steps.values():
                        self.assertGreaterEqual(counts["pack_gets"], 0)
                        self.assertGreaterEqual(counts["pack_bytes"], counts["pack_gets"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
