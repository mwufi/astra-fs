"""Opt-in Linux regression. Run python -B tests/blender_render.py ./drift with bpy and FUSE 3."""

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import numpy as np

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
from blender_fixture import mounted, require

SHOT = "shots/orb.blend"
MODEL = "models/mesh.blend"
MAP = "models/checker.png"
SIDE = 64


def generate(src):
    import bpy

    bpy.ops.wm.read_factory_settings(use_empty=True)
    (src / "models").mkdir(parents=True)
    (src / "shots").mkdir()
    image = bpy.data.images.new("checker", width=8, height=8)
    image.file_format = "PNG"
    image.filepath_raw = str(src.parent / "blue.png")
    image.pixels = [0, 0, 1, 1] * 64
    image.save()
    image.filepath_raw = str(src / MAP)
    colors = [(1, 0, 0, 1), (0, 1, 0, 1)]
    image.pixels = [v for i in range(64) for v in colors[(i + i // 8 + 1) % 2]]
    image.save()
    bpy.data.images.remove(image)

    bpy.ops.mesh.primitive_uv_sphere_add(segments=32, ring_count=16)
    orb = bpy.context.object
    orb.name = "Orb"
    material = bpy.data.materials.new("Checker")
    orb.data.materials.append(material)
    tree = material.node_tree
    tree.nodes.clear()
    texture = tree.nodes.new("ShaderNodeTexImage")
    texture.image = bpy.data.images.load(str(src / MAP))
    texture.image.filepath = "//checker.png"
    texture.interpolation = "Closest"
    emit = tree.nodes.new("ShaderNodeEmission")
    output = tree.nodes.new("ShaderNodeOutputMaterial")
    tree.links.new(texture.outputs["Color"], emit.inputs["Color"])
    tree.links.new(emit.outputs["Emission"], output.inputs["Surface"])
    bpy.ops.wm.save_as_mainfile(filepath=str(src / MODEL), compress=True, relative_remap=False)

    bpy.ops.wm.read_factory_settings(use_empty=True)
    with bpy.data.libraries.load(str(src / MODEL), link=True) as (_, data):
        data.objects = ["Orb"]
    orb = data.objects[0]
    orb.library.filepath = "//../models/mesh.blend"
    bpy.context.collection.objects.link(orb)
    bpy.ops.object.camera_add(location=(0, 0, 4))
    scene = bpy.context.scene
    scene.camera = bpy.context.object
    scene.camera.data.type = "ORTHO"
    scene.camera.data.ortho_scale = 2.8
    scene.render.engine = "CYCLES"
    scene.cycles.device = "CPU"
    scene.cycles.samples = 4
    scene.cycles.seed = 8
    scene.cycles.use_denoising = scene.cycles.use_adaptive_sampling = False
    scene.render.threads_mode = "FIXED"
    scene.render.threads = 1
    scene.render.resolution_x = scene.render.resolution_y = SIDE
    scene.render.resolution_percentage = 100
    scene.render.image_settings.file_format = "PNG"
    scene.view_settings.view_transform = "Standard"
    bpy.ops.wm.save_as_mainfile(filepath=str(src / SHOT), compress=True, relative_remap=False)
    shutil.copyfile(src.parent / "blue.png", (src / SHOT).with_name("checker.png"))


def render(tree, output):
    import bpy

    bpy.ops.wm.read_factory_settings(use_empty=True)
    bpy.context.preferences.filepaths.use_scripts_auto_execute = False
    bpy.ops.wm.open_mainfile(filepath=str(tree / SHOT), use_scripts=False, load_ui=False)
    scene = bpy.context.scene
    require(scene.render.engine == "CYCLES" and scene.cycles.device == "CPU", "wrong engine")
    orb = scene.objects["Orb"]
    require(orb.library and not orb.is_missing and len(orb.data.polygons) == 512, "bad sphere")
    scene.render.filepath = str(output.with_suffix(".png"))
    require(bpy.ops.render.render(write_still=True) == {"FINISHED"}, "render failed")
    decoded = bpy.data.images.load(scene.render.filepath)
    decoded.colorspace_settings.name = "Non-Color"
    rgb = np.asarray(decoded.pixels).reshape(SIDE * SIDE, 4)[:, :3]
    np.rint(rgb * 255).astype(np.uint8).tofile(output)


def exercise(binary, work):
    src, store, mnt, dest = [work / name for name in ("src", "store", "mnt", "selected")]
    env = {k: v for k, v in os.environ.items() if not k.startswith("DRIFT_")}
    python = [sys.executable, "-I", "-B"]

    def run(*cmd):
        p = subprocess.run(cmd, env=env, capture_output=True, timeout=120, check=False)
        require(p.returncode == 0, f"{cmd} failed: {(p.stdout + p.stderr)[-2500:]!r}")
        return p.stdout.strip()

    def pixels(tree, name):
        output = work / (name + ".rgb")
        run(*python, __file__, "_render", tree, output)
        return np.fromfile(output, dtype=np.uint8).reshape(SIDE * SIDE, 3)

    run(*python, __file__, "_generate", src)
    original = pixels(src, "reference")
    red, green, blue = (original > 220).sum(axis=0)
    require(min(red, green) > 500 and blue == 0, "expected a red and green checker pattern")
    expected = {name: (src / name).read_bytes() for name in (SHOT, MODEL, MAP)}
    cli = [binary, "--store", store]
    pin = run(*cli, "push", src).decode()
    shutil.rmtree(src)
    run(*cli, "verify", pin)
    mnt.mkdir()
    with tempfile.TemporaryFile() as log:
        with mounted(binary, store, mnt, env, False, log):
            require(os.statvfs(mnt).f_flag & os.ST_RDONLY, "mount is writable")
            data = run(*python, SCRIPTS / "blender_inputs.py", mnt, SHOT, "--commit", pin)
        log.seek(0)
        lines = log.read().splitlines()
        require(f"pinned {pin}".encode() in lines, "wrong mounted revision")
        stats = json.loads(next(line for line in lines if line.startswith(b"{")))
    report = json.loads(data)
    require(report["paths"] == sorted(expected) and not report["issues"], report)
    reviewed = work / "reviewed.json"
    reviewed.write_bytes(data)
    plan = [
        *python,
        SCRIPTS / "checkout_plan.py",
        "--bin",
        binary,
        "--store",
        store,
        pin,
        "--blender-inputs",
        reviewed,
    ]
    preview = json.loads(run(*plan))
    require(preview["paths"] == sorted(expected), "planner selected unexpected inputs")
    require(preview["logical_bytes"] == sum(map(len, expected.values())), "wrong logical size")
    checkout = json.loads(
        run(
            *plan,
            "--checkout",
            dest,
            "--max-logical-bytes",
            "524288",
            "--max-get-bytes",
            "524288",
            "--max-gets",
            "10",
        )
    )
    require(checkout["actual"] == preview["cold_total"], "unexpected cold checkout cost")
    actual = {str(p.relative_to(dest)): p.read_bytes() for p in dest.rglob("*") if p.is_file()}
    require(actual == expected, "sparse checkout differs from source selection")
    store.rename(work / "detached")
    require(not src.exists() and not store.exists() and not os.path.ismount(mnt), "still online")
    restored = pixels(dest, "offline")
    require(np.array_equal(original, restored), "decoded pixels differ after offline checkout")
    shutil.copyfile(work / "blue.png", dest / MAP)
    changed = pixels(dest, "negative")
    different = int(np.any(original != changed, axis=1).sum())
    require(different > 1200 and (changed[:, 2] > 220).sum() > 1200, "texture control failed")
    return {
        "binary_sha256": hashlib.sha256(binary.read_bytes()).hexdigest(),
        "blender": report["blender"],
        "engine": "Cycles CPU",
        "commit": pin,
        "paths": report["paths"],
        "mount_get_bytes": stats["get_bytes"],
        "checkout": checkout,
        "identical_pixels": len(restored),
        "rgb_sha256": hashlib.sha256(restored.tobytes()).hexdigest(),
        "changed_pixels": different,
    }


if __name__ == "__main__":
    if sys.argv[1:2] == ["_generate"]:
        generate(Path(sys.argv[2]))
    elif sys.argv[1:2] == ["_render"]:
        render(Path(sys.argv[2]), Path(sys.argv[3]))
    else:
        with tempfile.TemporaryDirectory() as tmp:
            binary = Path(sys.argv[1]).resolve(strict=True)
            print(json.dumps(exercise(binary, Path(tmp)), indent=2))
