"""Native local branch spelling, concurrent publication and optional timings.

Run with DRIFT_BIN=/path/to/candidate and pass --benchmark /path/to/baseline
to compare real CLI calls on the same temporary, offline object store.
"""

from __future__ import annotations

import concurrent.futures
import json
import os
import statistics
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from reference.driftfs.repo import Repo

CLI = Path(os.environ.get("DRIFT_BIN", ROOT / "drift")).resolve()


class Workspace:
    def __init__(self, directory):
        self.root = Path(directory).resolve()
        self.store = self.root / "objects"
        self.refs = self.store / "refs"
        source = self.root / "source"
        source.mkdir()
        (source / "file").write_bytes(b"before")
        self.pin = Repo(self.store).push("main", source).id
        self.folding = (self.refs / "MAIN").exists()
        self.env = {"HOME": str(self.root), "TMPDIR": str(self.root),
                    "DRIFT_STORE": str(self.store), "PATH": os.defpath}

    def call(self, *args, binary=CLI):
        return subprocess.run([binary, *args], env=self.env, cwd=self.root,
                              capture_output=True, text=True, timeout=60)


@unittest.skipUnless(CLI.is_file(), "set DRIFT_BIN to the native Blood CLI")
class BranchCase(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="branch-case-")
        self.addCleanup(temp.cleanup)
        self.ws = Workspace(temp.name)

    def cli(self, *args, status=0):
        result = self.ws.call(*args)
        self.assertEqual(result.returncode, status, (args, result.stdout, result.stderr))
        if status == 3:
            self.assertIn("conflict", result.stderr)
        return result.stdout.strip()

    def test_alias_cannot_resolve_or_publish_into_main(self):
        ws = self.ws
        replacement = ws.root / "replacement"
        replacement.write_bytes(b"changed")
        self.cli("head", "MAIN", status=3 if ws.folding else 1)
        self.cli("checkout", "mAin", "unsafe", status=3 if ws.folding else 1)
        self.assertFalse((ws.root / "unsafe").exists())
        if ws.folding:
            self.cli("fork", ws.pin, "MAIN", status=3)
            self.cli("replace", "file", replacement, "-b", "mAin", "--base", ws.pin, status=3)
            self.assertEqual(os.listdir(ws.refs), ["main"])
        else:
            self.cli("fork", ws.pin, "MAIN")
            updated = self.cli("replace", "file", replacement, "-b", "MAIN", "--base", ws.pin)
            self.assertNotEqual(updated, ws.pin)
            self.assertEqual(self.cli("head", "MAIN"), updated)
            self.assertEqual(self.cli("cat", "MAIN", "file"), "changed")
        self.assertEqual(self.cli("head", "main"), ws.pin)
        self.assertEqual(self.cli("cat", "main", "file"), "before")

    def test_exact_mixed_case_and_numeric_names_survive_audit(self):
        ws = self.ws
        names = ["Qa.1-build_2", "RELEASE", "12345", "a" * 127 + "Z"]
        for name in names:
            self.cli("fork", ws.pin, name)
            self.assertEqual(self.cli("head", name), ws.pin)
            if name.swapcase() != name:
                self.cli("head", name.swapcase(), status=3 if ws.folding else 1)
        expected = sorted(names + ["main"])
        self.assertEqual(json.loads(self.cli("branches")), expected)
        heads = json.loads(self.cli("audit"))["heads"]
        self.assertEqual([h["branch"] for h in heads], expected)
        self.assertEqual({h["id"] for h in heads}, {ws.pin})

    def test_concurrent_case_only_forks(self):
        ws = self.ws
        names = ["topic", "Topic", "TOPIC"]
        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
            calls = list(pool.map(lambda name: ws.call("fork", ws.pin, name), names * 2))
        self.assertTrue(all(p.returncode in (0, 3) for p in calls), [p.stderr for p in calls])
        winners = [name for name, p in zip(names * 2, calls) if p.returncode == 0]
        self.assertEqual(len(winners), 1 if ws.folding else len(names))
        self.assertEqual(json.loads(self.cli("branches")), sorted(winners + ["main"]))
        for name in names:
            self.cli("head", name, status=0 if name in winners else 3)


def benchmark(baseline, rounds=7):
    """Time warm local commands, including process startup. Check every report."""
    binaries = {"baseline": Path(baseline).resolve(), "candidate": CLI}
    with tempfile.TemporaryDirectory(prefix="branch-benchmark-") as directory:
        ws = Workspace(directory)
        previous = 1
        for count in (1, 256, 2048):
            for n in range(previous, count):
                (ws.refs / f"job-{n:04}").write_text(ws.pin)
            previous = count
            for args in (("head", "main"), ("branches",), ("audit",)):
                times = {key: [] for key in binaries}
                order = list(binaries)
                expected = None
                for trial in range(rounds + 1):
                    order.reverse()
                    for key in order:
                        start = time.perf_counter_ns()
                        result = ws.call(*args, binary=binaries[key])
                        elapsed = (time.perf_counter_ns() - start) / 1e6
                        result.check_returncode()
                        if expected is None:
                            expected = result.stdout
                            if args[0] == "head":
                                assert expected.strip() == ws.pin
                            elif args[0] == "branches":
                                assert len(json.loads(expected)) == count
                            else:
                                assert len(json.loads(expected)["heads"]) == count
                        if result.stdout != expected:
                            raise RuntimeError("commands disagree")
                        if trial:
                            times[key].append(elapsed)
                print(json.dumps({"folding": ws.folding, "branches": count, "command": args[0],
                                  "trials": rounds, "median_ms": {
                                      key: round(statistics.median(t), 3) for key, t in times.items()
                                  }}), flush=True)


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--benchmark":
        benchmark(sys.argv[2])
    else:
        unittest.main()
