"""Exercise the scanner with disposable Blender 5.3 scenes. Run in an isolated worker."""

import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import bpy

SCANNER = Path(__file__).resolve().parents[1] / "scripts/blender_inputs.py"
SHOT = "shots/010/shot.blend"
SET = "sets/set.blend"
MODEL = "models/rock/model.blend"
MAP = "models/rock/stone.png"
PIN = "ab" * 32


def reset():
    bpy.ops.wm.read_factory_settings(use_empty=True)
    bpy.context.preferences.filepaths.save_version = 0
    bpy.context.preferences.filepaths.use_scripts_auto_execute = False


def save(path):
    bpy.ops.wm.save_as_mainfile(filepath=str(path), compress=True, relative_remap=False)


def project(root):
    for path in (SHOT, SET, MODEL):
        (root / path).parent.mkdir(parents=True)
    reset()
    mesh = bpy.data.meshes.new("Rock")
    mesh.from_pydata([(0, 0, 0), (1, 0, 0), (0, 1, 0)], [], [(0, 1, 2)])
    bpy.context.collection.objects.link(bpy.data.objects.new("Origin", mesh))
    material = bpy.data.materials.new("Granite")
    mesh.materials.append(material)
    generated = bpy.data.images.new("stone", width=4, height=4)
    generated.filepath_raw = str(root / MAP)
    generated.file_format = "PNG"
    generated.save()
    bpy.data.images.remove(generated)
    texture = bpy.data.images.load(str(root / MAP))
    texture.filepath = "//stone.png"
    material.node_tree.nodes.new("ShaderNodeTexImage").image = texture
    save(root / MODEL)

    reset()
    with bpy.data.libraries.load(str(root / MODEL), link=True) as (_, data):
        data.meshes = ["Rock"]
    mesh = data.meshes[0]
    mesh.library.filepath = "//../models/rock/model.blend"
    bpy.context.collection.objects.link(bpy.data.objects.new("Boulder", mesh))
    save(root / SET)

    reset()
    with bpy.data.libraries.load(str(root / SET), link=True) as (_, data):
        data.objects = ["Boulder"]
    obj = data.objects[0]
    obj.library.filepath = "//../../sets/set.blend"
    bpy.context.collection.objects.link(obj)
    packed = bpy.data.images.load(str(root / MAP))
    packed.pack()
    packed.filepath = "//internal.png"
    packed.use_fake_user = True
    save(root / SHOT)
    (root / SHOT).with_name("stone.png").write_bytes(b"decoy beside entry")


class Inputs(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / "export"
        project(self.root)

    def scan(self, status, entry=SHOT, root=None):
        cmd = [sys.executable, "-I", "-B", SCANNER, root or self.root, entry, "--commit", PIN]
        result = subprocess.run(cmd, capture_output=True, timeout=45)
        self.assertEqual(result.returncode, status, (result.stdout, result.stderr))
        report = json.loads(result.stdout)
        self.assertIs(report["offline_verified"], False)
        return report

    def test_nested_libraries(self):
        def snapshot():
            return {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()}

        before = snapshot()
        report = self.scan(0)
        self.assertEqual(before, snapshot())
        self.assertEqual(report["claimed_commit"], PIN)
        self.assertEqual(report["paths"], sorted([SHOT, SET, MODEL, MAP]))
        self.assertFalse(report["issues"])
        images = {row["raw"]: row for row in report["dependencies"] if row["kind"] == "image"}
        self.assertEqual(images["//stone.png"]["owner"], MODEL)
        self.assertEqual(images["//stone.png"]["path"], MAP)
        self.assertEqual(images["//internal.png"]["status"], "packed")
        links = {
            row["path"]: row["linked_from"]
            for row in report["dependencies"]
            if row["kind"] == "library"
        }
        self.assertEqual(links, {SET: SHOT, MODEL: SET})

        subset = self.root.parent / "selected"
        for path in report["paths"]:
            (subset / path).parent.mkdir(exist_ok=True, parents=True)
            shutil.copyfile(self.root / path, subset / path)
        self.root.rename(self.root.parent / "original")
        self.assertEqual(self.scan(0, root=subset), report)

    def test_missing(self):
        (self.root / MAP).unlink()
        report = self.scan(3)
        rows = {row["path"]: row["status"] for row in report["dependencies"]}
        self.assertEqual(rows[MAP], "missing")
        self.assertEqual(report["paths"], sorted([SHOT, SET, MODEL]))
        (self.root / MODEL).unlink()
        report = self.scan(3)
        rows = {row["path"]: row["status"] for row in report["dependencies"]}
        self.assertEqual(rows[MODEL], "missing")
        self.assertTrue(any("missing MESH" in issue for issue in report["issues"]))

    def test_ambiguous_and_escaped(self):
        root = self.root
        folder = (root / SHOT).parent
        outside = root.parent / "outside.png"
        outside.write_bytes((root / MAP).read_bytes())
        (folder / "escape.png").symlink_to(outside)
        (folder / "alias.png").symlink_to("stone.png")
        cases = {
            "//../../../outside.png": "escaped",
            "//escape.png": "escaped",
            "//alias.png": "ambiguous",
            str(outside): "escaped",
            str(root / MAP): "ambiguous",
            "s3://unmapped/stone.png": "unsupported",
            "stone.png": "ambiguous",
            "//seq001.png": "unsupported",
        }
        for raw in cases:
            image = bpy.data.images.load(str(root / MAP), check_existing=False)
            image.use_fake_user = True
            if raw == "//seq001.png":
                image.source = "SEQUENCE"
            image.filepath = raw
        (folder / "notes.txt").write_text("operator review")
        notes = bpy.data.texts.load(str(folder / "notes.txt"))
        notes.filepath = "//notes.txt"
        notes.use_fake_user = True
        module = bpy.data.texts.new("disabled.py")
        module.use_module = module.use_fake_user = True
        sentinel = root.parent / "script-ran"
        module.write(f"from pathlib import Path\nPath({str(sentinel)!r}).touch()\n")
        save(root / SHOT)
        report = self.scan(3)
        self.assertFalse(sentinel.exists())
        self.assertTrue(any("scripts disabled" in issue for issue in report["issues"]))
        rows = {row["raw"]: row for row in report["dependencies"]}
        for raw, status in cases.items():
            self.assertEqual(rows[raw]["status"], status, raw)
        self.assertEqual(rows["//notes.txt"]["kind"], "bpy")
        self.assertEqual(rows["//notes.txt"]["status"], "ambiguous")
        self.assertEqual(report["paths"], sorted([SHOT, SET, MODEL, MAP]))

    def test_reject_entry_escape(self):
        (self.root / "unsafe.blend").symlink_to("../outside.blend")
        self.assertIn("escaped", self.scan(1, "unsafe.blend")["error"])
        self.assertIn("error", self.scan(1, "../outside.blend"))

    def test_escaped_linked_model(self):
        outside = self.root.parent / "outside.blend"
        (self.root / MODEL).rename(outside)
        (self.root / MODEL).symlink_to(outside)
        report = self.scan(3)
        models = [row for row in report["dependencies"] if row.get("linked_from") == SET]
        self.assertEqual([row["status"] for row in models], ["escaped"])
        self.assertEqual(report["paths"], sorted([SHOT, SET]))

    def test_bad_scene(self):
        (self.root / "broken.blend").write_bytes(b"invalid file")
        self.assertIn("error", self.scan(1, "broken.blend"))


if __name__ == "__main__":
    unittest.main()
