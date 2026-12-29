"""Offline negative controls for the study calculations and evidence."""

import contextlib
import io
import json
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import assessment
import probes
import stable
import verify

ROOT = Path(__file__).resolve().parent


class Boundaries(unittest.TestCase):
    def test_valid_nesting(self):
        result = probes.breakdown(
            dict(start_ns=4, ack_ns=20, flush_ns=20),
            dict(write=(5, 23), commit=(25, 43), inner_w=(6, 22), inner_c=(26, 42)),
            iter([7, 11, 21, 27, 28, 29, 30, 31, 32, 33, 41]),
        )
        self.assertEqual(sum(result.values()), 40)
        self.assertEqual(result["stable"], 1)
        self.assertEqual(result["finalize"], 8)

    def test_clock_units(self):
        for scale in (1e-3, 1e3):
            with self.assertRaisesRegex(ValueError, "worker outside"):
                probes.breakdown(
                    dict(start_ns=4, ack_ns=20, flush_ns=20),
                    dict(write=(5, 23), commit=(25, 43), inner_w=(6, 22), inner_c=(26, 42)),
                    iter([v * scale for v in (7, 11, 21)]),
                )

    def test_bad_callback(self):
        with self.assertRaisesRegex(ValueError, "bracket"):
            probes.breakdown(
                dict(start_ns=4, ack_ns=20, flush_ns=20),
                dict(write=(5, 23), inner_w=(6, 24)),
                None,
            )

    def test_fail_closed_events(self):
        def event(wd=5, mask=stable.IN_CREATE, name=b"x"):
            return stable.HEADER.pack(wd, mask, 0, len(name) + 1) + name + b"\x00"

        for sample in (
            event(-1, 0x4000),
            event(mask=stable.IN_DELETE),
            event(wd=4),
            event(name=b".."),
            event(name=b"x/y"),
            event()[:-1],
        ):
            with self.assertRaises(OSError):
                list(stable.names(sample, 5))
        self.assertEqual(list(stable.names(event() + event(mask=stable.IN_MODIFY), 5)), ["x", "x"])

    def test_both_barriers_and_order(self):
        with patch.object(stable, "file_sync") as sync, patch.object(os, "fsync") as directory:
            calls = []
            sync.side_effect = lambda d, n: calls.append((d, n))
            directory.side_effect = lambda d: calls.append(d)
            stable.publish(lambda: calls.append("flush"), lambda: {"b", "a"}, 9)
            self.assertEqual(calls, ["flush", (9, "a"), (9, "b"), 9])
            sync.side_effect = OSError()
            with self.assertRaises(OSError):
                stable.publish(lambda: None, lambda: {"b"}, 9)
            self.assertEqual(directory.call_count, 1)
            sync.side_effect = None
            directory.side_effect = OSError()
            with self.assertRaises(OSError):
                stable.publish(lambda: None, lambda: {"b"}, 9)
            with self.assertRaises(OSError):
                stable.publish(lambda: None, set, 9)

    def test_sample_count_and_units(self):
        with self.assertRaisesRegex(ValueError, "incomplete"):
            assessment.paired([0] * 7, [0] * 7, 6)
        stats = assessment.paired([2_000_000] * 12, [1_000_000] * 12, 6)
        self.assertEqual(stats["delta_us"], 1000)
        self.assertEqual(stats["higher"], 12)
        self.assertEqual(stats["blocks"], 2)


class Evidence(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.repo = Path(os.environ["ASTRA_STUDY_SOURCE"]).resolve(strict=True)
        cls.good = json.loads((ROOT / "evidence.json").read_bytes())
        cls.second = json.loads((ROOT / "comparison.json").read_bytes())
        with contextlib.redirect_stdout(io.StringIO()):
            verify.validate(cls.good, cls.repo)
            assessment.validated(cls.second, cls.good, cls.repo)

    def reject(self, path, value, problem, *, first=False):
        record = json.loads((ROOT / ("evidence.json" if first else "comparison.json")).read_bytes())
        cursor = record
        for k in path[:-1]:
            cursor = cursor[k]
        cursor[path[-1]] = value
        with contextlib.redirect_stdout(io.StringIO()), self.assertRaisesRegex(ValueError, problem):
            if first:
                verify.validate(record, self.repo)
            else:
                assessment.validated(record, self.good, self.repo)

    def test_duplicate_time(self):
        self.reject(
            ["study", "rows", "layer_probe", 0, "components", "stable"], -1, "double-counted", first=True
        )

    def test_weaker_or_unknown_barrier(self):
        self.reject(["object_trace", 2, "ops"], [["object", "pwritev"]], "unverified barrier")
        self.reject(["syscalls", 1, "calls", "FLUSH", "object fsync"], 1, "stock completion", first=True)

    def test_incomplete_or_changed_images(self):
        self.reject(["matched", "checks", "lsvd_durable", 0], "stale", "cold image")
        self.reject(["matched", "identities_unchanged"], False, "file identity")
        self.reject(["matched", "initial_lengths", "layer.wal"], 0, "bad initial file")
        self.reject(["matched", "verified_object_sets"], 143, "missing publication")

    def test_bad_clock(self):
        self.reject(["matched", "clock", "resolution"], 1e-6, "bad clock")
        self.reject(["matched", "rows", "lsvd", 0, "write_ns"], 0, "wrong timer")
        self.reject(
            ["matched", "rows", "lsvd_durable", 0, "durable", "directory_sync_ns"],
            0,
            "bad adapter timing",
        )
        self.reject(["matched", "rows", "layer", 1, "start_ns"], 0, "overlap")

    def test_wrong_binary_or_sequence(self):
        self.reject(["matched", "binaries", "lsvd"], "unknown", "wrong binary")
        self.reject(["matched", "rows", "lsvd", 0, "slot"], -1, "wrong edit")
        self.reject(["scripts", "stable.py"], "unknown", "wrong script")


if __name__ == "__main__":
    unittest.main()
