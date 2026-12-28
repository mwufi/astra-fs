"""Run against the frozen 0.4 CLI with python3 tests/checkout_plan.py ./drift."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

TOOL = Path(__file__).resolve().parents[1] / "scripts/checkout_plan.py"
BLOCK = 4096


def caps(logical, size, gets):
    return [
        "--max-logical-bytes",
        str(logical),
        "--max-get-bytes",
        str(size),
        "--max-gets",
        str(gets),
    ]


class Planner(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.work = Path(tmp.name)
        cls.store = cls.work / "private-store-name"
        cls.env = {k: v for k, v in os.environ.items() if not k.startswith("DRIFT_")}
        cls.src = cls.work / "input"
        cls.src.mkdir()
        # Ten blocks in pack one. Two files share A and the middle file spans exactly half.
        files = {
            "--help": b"",
            "a": b"A",
            "b": b"B",
            "copy": b"A",
            "dir/model.blend": b"M",
            "dir/texture.png": b"T",
            "middle": b"12345",
            "shot.blend": b"Z",
        }
        for name, value in files.items():
            path = cls.src / name
            path.parent.mkdir(exist_ok=True)
            path.write_bytes(value * BLOCK)
        (cls.src / "alias").symlink_to("a")
        (cls.src / "terrain.bin").write_bytes(bytes(5 << 20))
        for i in range(1100):
            (cls.src / f"extra{i:04}").touch()
        cls.pin = cls.drift("push", cls.src).stdout.strip()

    @classmethod
    def drift(cls, *args):
        return subprocess.run(
            [BINARY, "--store", cls.store, "--stats", *args],
            env=cls.env,
            text=True,
            capture_output=True,
            check=True,
            timeout=30,
        )

    def invoke(self, *args, status=0, pin=None, binary=None):
        env = dict(self.env, DRIFT_CACHE=str(self.work / "unwanted"), DRIFT_CACHE_BYTES="invalid")
        result = subprocess.run(
            [
                sys.executable,
                "-I",
                "-B",
                TOOL,
                "--bin",
                binary or BINARY,
                "--store",
                self.store,
                self.pin if pin is None else pin,
                *args,
            ],
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        self.assertEqual(result.returncode, status, (args, result.stdout, result.stderr))
        self.assertNotIn(str(self.store), result.stdout + result.stderr)
        self.assertFalse((self.work / "unwanted").exists())
        return json.loads(result.stdout) if result.stdout else None

    def test_preview_and_exact_limits_match_native_reads(self):
        for i, (names, blocks, ranges, packs) in enumerate(
            [
                (["a", "copy", "b"], 2, 1, 0),
                (["a", "shot.blend"], 2, 2, 0),
                (["middle"], 10, 0, 1),
                (["a", "terrain.bin"], 1281, 1, 1),
                (["--help"], 0, 0, 0),
            ]
        ):
            with self.subTest(names=names):
                native = [arg for path in names for arg in ("--only", path)]
                flags = [f"--only={path}" for path in names]
                prefetch = self.drift(
                    "prefetch", self.pin, "--metadata", "--cache", self.work / f"meta{i}", *native
                )
                stats = json.loads(prefetch.stderr.splitlines()[-1])
                metadata = {key: stats[key] for key in ("gets", "get_bytes")}
                logical = sum((self.src / name).stat().st_size for name in names)
                preview = self.invoke(*flags)
                self.assertEqual(preview["status"], "preview")
                self.assertEqual(preview["metadata"], metadata)
                self.assertEqual(preview["logical_bytes"], logical)
                self.assertEqual(
                    preview["payload"],
                    {
                        "get_bytes": blocks * BLOCK,
                        "gets": ranges + packs,
                        "range_gets": ranges,
                        "full_packs": packs,
                    },
                )
                out = self.work / f"out{i}"
                limits = caps(
                    logical,
                    metadata["get_bytes"] + blocks * BLOCK,
                    metadata["gets"] + ranges + packs,
                )
                result = self.invoke(*flags, "--checkout", out, *limits)
                self.assertEqual(result["status"], "checked_out")
                self.assertEqual(result["actual"], preview["cold_total"])
                self.assertEqual({p.name for p in out.iterdir()}, set(names))
                for name in names:
                    self.assertEqual((out / name).read_bytes(), (self.src / name).read_bytes())

    def test_rejections_create_nothing(self):
        out = self.work / "rejected"
        flags = ["--only", "a", "--checkout", out]
        self.invoke(*flags, status=1)
        for limits in ((BLOCK - 1, 100000, 8), (BLOCK, BLOCK, 8), (BLOCK, 100000, 1)):
            report = self.invoke(*flags, *caps(*limits), status=3)
            self.assertEqual(report["status"], "rejected")
            self.assertTrue(report["exceeded"])
            self.assertFalse(out.exists())
        self.invoke(*flags, *caps(BLOCK, 100000, 8), "--max-gets", "8", status=1)
        out.mkdir()
        self.invoke(*flags, *caps(BLOCK, 100000, 8), status=1)
        self.assertFalse(list(out.iterdir()))

    def test_preview_without_payload_then_failed_extraction(self):
        out = self.work / "failed"
        packs = self.store / "packs"
        detached = packs.rename(self.work / "detached")
        self.addCleanup(detached.rename, packs)
        self.assertEqual(self.invoke("--only", "a")["payload"]["get_bytes"], BLOCK)
        failed = self.invoke("--only", "a", "--checkout", out, *caps(BLOCK, 100000, 8), status=1)
        self.assertEqual(failed["status"], "checkout_failed")
        self.assertFalse(failed["destination_exists"])
        self.assertFalse(out.exists())

    def test_bad_paths_and_pins(self):
        self.invoke(status=1)
        for pin in ("main", "", "A" * 64, "a" * 63):
            self.invoke("--only", "a", pin=pin, status=1)
        for path in (
            "",
            "/a",
            "../a",
            "dir//x",
            "dir/.",
            "dir",
            "alias",
            "missing",
            "a\n",
            "a*",
            "C:\\a",
        ):
            self.invoke("--only", path, status=1)
        self.invoke("--only", "a", "--only", "a", status=1)
        self.invoke("--only", "a", "--only", "a/x", status=1)

    def test_reviewed_scanner_inputs(self):
        entry, model, image = "shot.blend", "dir/model.blend", "dir/texture.png"
        library = {
            "kind": "library",
            "name": "Model",
            "owner": entry,
            "linked_from": entry,
            "raw": "//dir/model.blend",
            "path": model,
            "status": "present",
        }
        external = {
            "kind": "image",
            "name": "Texture",
            "owner": model,
            "source": "FILE",
            "raw": "//texture.png",
            "path": image,
            "status": "present",
        }
        packed = dict(external, name="Internal", raw="//internal.png", path=None, status="packed")
        paths = sorted([entry, model, image])
        report = {
            "schema": "astra-blender-inputs-v1",
            "blender": "5.3.1",
            "claimed_commit": self.pin,
            "entry": entry,
            "paths": paths,
            "issues": [],
            "offline_verified": False,
            "dependencies": [library, external, packed],
        }
        source = self.work / "report.json"
        source.write_text(json.dumps(report))
        flags = ["--blender-inputs", source]
        out = self.work / "linked"
        result = self.invoke(
            *flags, "--only", "a", "--checkout", out, *caps(4 * BLOCK, 1000000, 10)
        )
        self.assertEqual(result["paths"], sorted([*paths, "a"]))
        self.assertEqual(result["actual"], result["cold_total"])
        self.assertEqual(
            {str(p.relative_to(out)) for p in out.rglob("*") if p.is_file()}, set(result["paths"])
        )
        self.invoke(*flags, "--only", entry, status=1)
        for change in (
            {"claimed_commit": "0" * 64},
            {"issues": ["unresolved"]},
            {"paths": paths + ["b"]},
            {"paths": []},
            {"paths": paths * 2},
            {"entry": "../bad.blend"},
            {"dependencies": [library, dict(external, status="ambiguous")]},
            {"dependencies": [library, dict(external, owner=entry)]},
            {"dependencies": [library, external, dict(packed, path="secret")]},
            {"dependencies": [dict(library, linked_from=model), external]},
        ):
            source.write_text(json.dumps(report | change))
            self.invoke(*flags, status=1)
        for raw in ("{}", "{", "null", '{"paths":[],"paths":[]}', " " * (1 << 20) + "{}"):
            source.write_text(raw)
            self.invoke(*flags, status=1)

    def test_wrong_checkout_counters_flag_existing_destination(self):
        wrapper = self.work / "count"
        wrapper.write_text(
            "#!/usr/bin/env python3\nimport subprocess, sys, json\n"
            f"p = subprocess.run([{str(BINARY)!r}, *sys.argv[1:]], stderr=subprocess.PIPE, check=True)\n"
            "if 'checkout' in sys.argv:\n"
            "    counts = json.loads(p.stderr.splitlines()[-1])\n"
            "    counts['get_bytes'] += 1\n"
            "    print(json.dumps(counts), file=sys.stderr)\n"
            "else: sys.stderr.buffer.write(p.stderr)\n"
        )
        wrapper.chmod(0o700)
        out = self.work / "mismatch"
        result = self.invoke(
            "--only", "a", "--checkout", out, *caps(BLOCK, 100000, 8), binary=wrapper, status=4
        )
        self.assertEqual(result["status"], "mismatch")
        self.assertTrue(result["destination_exists"])
        self.assertEqual((out / "a").read_bytes(), b"A" * BLOCK)


if __name__ == "__main__":
    BINARY = Path(sys.argv.pop(1)).resolve(strict=True)
    unittest.main(verbosity=2)
