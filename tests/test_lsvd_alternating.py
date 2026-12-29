"""Offline integrity checks for the paired LSVD lab and its supplemental trace."""

import contextlib
import copy
import io
import itertools
import json
import sys
import tempfile
import unittest
import xml.etree.ElementTree as xml
from collections import Counter
from pathlib import Path
from statistics import median
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts" / "lsvd_lab"))
import alternating
import alternating_boat
import alternating_plot
import alternating_report as stats
import barriers
import boat
import driver
import paired_plot
import sync_report
import workload

DATA = Path(__file__).resolve().parents[1] / "docs" / "benchmarks"


def evidence(name):
    return json.loads((DATA / f"lsvd-{name}.json").read_bytes())


class Alternating(unittest.TestCase):
    def test_every_cycle_is_position_and_predecessor_balanced(self):
        orders = list(alternating.orders())
        self.assertEqual(len(orders), len(list(barriers.trace())))
        self.assertEqual(orders, list(alternating.orders()))
        for offset in range(0, len(orders), stats.BLOCK):
            cycle = orders[offset : offset + stats.BLOCK]
            for axis in (cycle, zip(*cycle, strict=True)):
                for row in axis:
                    self.assertCountEqual(row, alternating.LABELS)
            pairs = Counter(pair for row in cycle for pair in itertools.pairwise(row))
            self.assertEqual(pairs, Counter(itertools.permutations(alternating.LABELS, 2)))

    def test_one_request_at_a_time_with_readback(self):
        events = []
        order = list(alternating.LABELS)
        edit = ("spread_4096", 0, b"z" * 4096)
        with (
            tempfile.TemporaryDirectory() as folder,
            contextlib.ExitStack() as stack,
            contextlib.redirect_stdout(io.StringIO()),
            patch.object(alternating, "initial", return_value=bytes(4096)),
            patch.object(barriers, "trace", return_value=[edit]),
            patch.object(alternating, "orders", return_value=[order]),
            patch.object(
                alternating.guest, "syncfs", side_effect=lambda p: events.append(("disk", p.parent.name))
            ),
        ):
            homes = {key: Path(folder) / key for key in order}
            handles = {}
            for key, home in homes.items():
                (home / "objects").mkdir(parents=True)
                stream = stack.enter_context((home / "objects/image").open("w+b", buffering=0))
                stream.truncate(4096)
                handles[key] = stream.fileno()
            labels = {fd: key for key, fd in handles.items()}
            read = alternating.os.pread

            def readback(fd, *args):
                events.append(("read", labels[fd]))
                return read(fd, *args)

            with (
                patch.object(
                    alternating.os, "fsync", side_effect=lambda fd: events.append(("file", labels[fd]))
                ),
                patch.object(alternating.os, "pread", side_effect=readback),
            ):
                rows, checksum = alternating.exercise(handles, homes)
            self.assertEqual([r["engine"] for r in rows], order)
            self.assertEqual(checksum, workload.digest(edit[2]))
            self.assertEqual(
                events,
                [("disk", "lsvd")]
                + [(step, label) for label in order for step in ("file", "disk", "read")],
            )

    def test_complete_trace_and_reported_differences(self):
        data = evidence("alternating-3a2eb62")
        estimates = stats.summary(data)
        self.assertEqual(len(estimates), 6)
        for row in estimates:
            times = stats.samples(data, row["width"])
            delta = [new - old for new, old in zip(times[row["after"]], times[row["before"]], strict=True)]
            self.assertEqual(row["paired_ns"], median(delta))
            self.assertEqual(row["faster"], sum(v < 0 for v in delta))
            self.assertEqual(row["count"], barriers.COUNT)
        # These are exploratory intervals on one frozen trace. The median of
        # paired differences can have the opposite sign to a difference of medians.
        self.assertLess(estimates[4]["paired_ns"], 0)
        self.assertGreater(estimates[4]["after_ns"] - estimates[4]["before_ns"], 0)
        self.assertLess(estimates[4]["low_ns"], 0)
        self.assertGreater(estimates[4]["high_ns"], 0)

    def test_resample_whole_balanced_blocks(self):
        # Every block has the same four wildly different observations. A
        # pointwise bootstrap could return a non-degenerate interval here.
        block = [-1000, -100, 104, 2000]
        self.assertEqual(stats.interval(block * (barriers.COUNT // len(block))), (2, 2))
        with self.assertRaisesRegex(ValueError, "incomplete cycles"):
            stats.interval(block)

    def test_reject_overlap_corruption_and_wrong_order(self):
        original = evidence("alternating-3a2eb62")
        for field, value, issue in (
            ("start_ns", 0, "overlapping"),
            ("slot", 3, "wrong order"),
            ("total_ns", 1, "incorrect total"),
            ("offset", 0, "different write"),
        ):
            data = copy.deepcopy(original)
            data["rows"][1][field] = value
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, issue):
                stats.validate(data)
        original["sha256"]["lsvd"] = "0" * 64
        with self.assertRaisesRegex(ValueError, "image mismatch"):
            stats.validate(original)

    def test_reject_relabeling_executables(self):
        previous = evidence("boat-54f042e")
        focus = evidence("boat-3a2eb62")
        observed = evidence("alternating-3a2eb62")
        # Exercise the binding itself here. The evidence replay checks both
        # complete source matrices and all image digests independently.
        with patch.object(stats.report, "validate"):
            raw = {k: v for k, v in observed.items() if k not in ("revisions", "archive_sha256")}
            self.assertEqual(stats.bind(raw, previous, focus), observed)
            fake = copy.deepcopy(raw)
            fake["binary_sha256"]["prior"] = fake["binary_sha256"]["candidate"]
            with self.assertRaisesRegex(ValueError, "unexpected executable"):
                stats.bind(fake, previous, focus)
            wrong = copy.deepcopy(focus)
            wrong["archive_sha256"]["harness"] = "f" * 64
            with self.assertRaisesRegex(ValueError, "different harnesses"):
                stats.bind(raw, previous, wrong)
            observed["revisions"]["candidate"] = "f" * 40
            with self.assertRaisesRegex(ValueError, "differs in revisions"):
                stats.bind(observed, previous, focus)

    def test_kernel_stat_fields(self):
        disk = driver.Disk(None)
        for name, size in (("/", 0), ("/volume", workload.SIZE), (None, workload.SIZE)):
            stat = disk.getattr(name, 1 if name is None else None)
            self.assertEqual(stat["st_size"], size)
            self.assertEqual(stat["st_blocks"] * 512, size)
            self.assertEqual(stat["st_blksize"], workload.PAGE)
            self.assertEqual(stat["st_mtime"], 0)

    def test_tree_call_rendering(self):
        timing = {"http_tree": 1234999}
        self.assertEqual(sync_report.route_timing([{}], "http_tree"), "No call")
        self.assertEqual(sync_report.route_timing([{}, timing], "http_tree"), "1 of 2 writes")
        self.assertEqual(sync_report.route_timing([timing], "http_tree"), "1.235")
        for pin, missing in (("3a2eb62", 0), ("45ef7a9", 1)):
            chart = sync_report.render(evidence(f"sync-{pin}"))
            self.assertEqual(chart, (DATA / f"lsvd-sync-{pin}.svg").read_text())
            self.assertEqual(chart.count("No call"), missing)

    def test_receipt_trace_eliminates_only_the_tree_call_in_both_orders(self):
        for suffix in ("", "-reverse"):
            trace = evidence("sync-45ef7a9" + suffix)
            for label, rows in trace["diagnostics"].items():
                expected = {
                    "http_head",
                    "http_patch",
                    "gateway_patch",
                    "native_patch",
                    "record",
                    "acknowledge",
                }
                if trace["revisions"][label].startswith("f1600dd"):
                    expected.add("http_tree")
                self.assertEqual(len(rows), 2 * barriers.COUNT)
                for row in rows:
                    self.assertEqual(set(row["inclusive_ns"]), expected)

    def test_replay_matched_figures(self):
        for pin in ("3a2eb62", "45ef7a9"):
            charts = {
                "alternating": alternating_plot.render(evidence(f"alternating-{pin}")),
                "paired": paired_plot.render(
                    evidence(f"sync-{pin}"), evidence(f"sync-{pin}-reverse"), evidence(f"boat-{pin}")
                ),
            }
            for name, body in charts.items():
                self.assertEqual(xml.fromstring(body).get("role"), "img")
                self.assertEqual(body, (DATA / f"lsvd-{name}-{pin}.svg").read_text())

    def test_cleanup_on_probe_failure(self):
        with tempfile.TemporaryDirectory() as folder, contextlib.redirect_stdout(io.StringIO()):
            lab = Mock(output=Path(folder), work="test-home")
            lab.launch.return_value = ["guest"]
            lab.find_owned.return_value = []
            matrices = [(f"matrix-{i}", {"candidate": str(i)}, {}) for i in range(2)]
            with (
                patch.object(boat, "LAB", return_value=lab),
                patch.object(boat, "execute") as run,
                patch.object(alternating_boat, "alternate", side_effect=RuntimeError("bad image")),
                self.assertRaisesRegex(RuntimeError, "bad image"),
            ):
                alternating_boat.run(Path(folder), matrices, False)
            lab.launch.assert_called_once_with(1)
            self.assertEqual(run.call_count, 2)
            lab.stop_owned.assert_called_once_with()
            lab.find_owned.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
