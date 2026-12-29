"""Opt-in Blender lab. See examples/worldbuild/README.md for the two executable paths."""

import hashlib
import json
import os
import platform
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BEACON = "kit/beacon.blend"
NEEDED = [BEACON, "sets/headland.blend", "shots/inlet.blend"]
UNUSED = "sets/offshore.blend"


def files(root):
    return {p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in root.rglob("*") if p.is_file()}


@unittest.skipUnless(os.getenv("BLENDER_BIN") and os.getenv("DRIFT_BIN"),
                     "set BLENDER_BIN and DRIFT_BIN for the headless worldbuild lab")
class Worldbuild(unittest.TestCase):
    def test_linked_world(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = self.exercise(Path(tmp).resolve())
            print(json.dumps(result, indent=2))

    def exercise(self, work):
        blender = Path(os.environ["BLENDER_BIN"]).resolve(strict=True)
        binary = Path(os.environ["DRIFT_BIN"]).resolve(strict=True)
        source, store = work / "source", work / "objects"
        env = dict(PATH="/usr/bin:/bin", OMP_NUM_THREADS="1", OPENBLAS_NUM_THREADS="1",
                   VECLIB_MAXIMUM_THREADS="1", PYTHONDONTWRITEBYTECODE="1")
        for name in ("HOME", "TMPDIR", "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "BLENDER_USER_RESOURCES",
                     "BLENDER_USER_CONFIG", "BLENDER_USER_SCRIPTS", "BLENDER_USER_DATAFILES",
                     "BLENDER_USER_EXTENSIONS"):
            (work / name).mkdir()
            env[name] = str(work / name)

        def run(*args, status=0):
            p = subprocess.run(args, cwd=work, env=env, timeout=90, stdin=subprocess.DEVNULL,
                               capture_output=True, text=True)
            self.assertEqual(p.returncode, status, (p.stdout + p.stderr)[-1800:])
            return p

        def scene(*args):
            run(blender, "-b", "--factory-startup", "--disable-autoexec", "--offline-mode",
                "-t", "1", "--python-exit-code", "1", "--python",
                ROOT / "examples/worldbuild/scene.py", "--", *args)

        def drift(*args):
            return run(binary, "--store", store, *args).stdout.strip()

        scene("build", source)
        original = files(source)
        unused_bytes = (source / UNUSED).stat().st_size
        self.assertEqual(set(original), {*NEEDED, UNUSED})
        pin = drift("push", source)
        drift("fork", pin, "tower")
        revised = work / "revised.blend"
        updated = drift("replace", BEACON, revised, "-b", "tower", "--base", pin)
        new_hash = hashlib.sha256(revised.read_bytes()).hexdigest()
        self.assertNotEqual(original[BEACON], new_hash)
        stale = run(binary, "--store", store, "replace", BEACON, source / BEACON,
                    "-b", "tower", "--base", pin, status=3)
        self.assertIn("conflict", stale.stderr)
        pins = {"main": pin, "tower": updated}
        self.assertEqual({b: drift("head", b) for b in pins}, pins)
        shutil.rmtree(source)
        revised.unlink()

        result = dict(arch=platform.machine(), macos=platform.mac_ver()[0],
                      drift=drift("--version"), binary_sha256=hashlib.sha256(binary.read_bytes()).hexdigest(),
                      paths=NEEDED, omitted=UNUSED, omitted_bytes=unused_bytes, stale_exit=stale.returncode)
        for branch, revision in pins.items():
            full, sparse = work / "reference", work / branch
            p = run(binary, "--store", store, "--stats", "checkout", revision, full)
            self.assertEqual(p.stdout.strip(), revision)
            total = json.loads(p.stderr.splitlines()[-1])
            expected = original if branch == "main" else original | {BEACON: new_hash}
            self.assertEqual(files(full), expected)
            reference = work / f"{branch}-full"
            scene("render", full, revision, reference)
            report = reference.with_suffix(".json")
            scan = json.loads(report.read_text())
            self.assertEqual(scan["paths"], NEEDED)
            result["blender"] = scan["blender"]
            shutil.rmtree(full)

            plan = json.loads(run(
                sys.executable, "-IB", ROOT / "scripts/checkout_plan.py", revision,
                "--bin", binary, "--store", store, "--blender-inputs", report, "--checkout", sparse,
                "--max-logical-bytes", "524288", "--max-get-bytes", "524288", "--max-gets", "10",
            ).stdout)
            self.assertEqual(plan["actual"], plan["cold_total"])
            self.assertEqual(files(sparse), {name: expected[name] for name in NEEDED})
            saved = total["get_bytes"] - plan["actual"]["get_bytes"]
            self.assertGreater(saved, total["get_bytes"] // 2)
            result[branch] = dict(pin=revision, full={k: total[k] for k in ("get_bytes", "gets")},
                                  sparse=plan["actual"], saved_bytes=saved,
                                  selected_file_bytes=plan["logical_bytes"])

        # No source, full tree or object store remains available to either fresh renderer.
        shutil.rmtree(store)
        pixels = {}
        for branch, revision in pins.items():
            output = work / f"{branch}-offline"
            scene("render", work / branch, revision, output)
            rgb = output.with_suffix(".rgb").read_bytes()
            self.assertEqual(len(rgb), 256 * 192 * 3)
            self.assertTrue(rgb == (work / f"{branch}-full.rgb").read_bytes(), "offline RGB mismatch")
            result[branch].update(matched_pixels=len(rgb) // 3, rgb_sha256=hashlib.sha256(rgb).hexdigest())
            pixels[branch] = rgb
        changed = sum(pixels["main"][i:i + 3] != pixels["tower"][i:i + 3]
                      for i in range(0, len(pixels["main"]), 3))
        self.assertGreater(changed, 500)
        result["changed_pixels"] = changed
        if destination := os.getenv("WORLDBUILD_OUTPUT"):
            target = Path(destination)
            target.mkdir()
            for branch in pins:
                shutil.copyfile(work / f"{branch}-offline.png", target / f"{branch}.png")
        return result


if __name__ == "__main__":
    unittest.main()
