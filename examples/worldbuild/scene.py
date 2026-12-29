"""Run through Blender in background mode on the generated project only."""

import json
import sys
from math import cos, sin, tau
from pathlib import Path

import bpy
import numpy as np
from mathutils import Vector

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
from blender_inputs import scan

SHOT = "shots/inlet.blend"
LIBRARIES = {"Headland": "sets/headland.blend", "Beacon": "kit/beacon.blend"}
CREAM, IRON, RED = (0.96, 0.82, 0.58), (0.025, 0.047, 0.08), (0.82, 0.065, 0.018)


def paint(obj, color):
    name = str(color)
    if name not in bpy.data.materials:
        material = bpy.data.materials.new(name)
        shader = material.node_tree.nodes["Principled BSDF"]
        shader.inputs["Base Color"].default_value = (*color, 1)
        shader.inputs["Roughness"].default_value = 0.86
    obj.data.materials.append(bpy.data.materials[name])
    return obj


def tier(x, y, z, height, radius, color, top=None, sides=12):
    bpy.ops.mesh.primitive_cone_add(
        vertices=sides, radius1=radius, radius2=radius if top is None else top,
        depth=height, location=(x, y, z + height / 2)
    )
    return paint(bpy.context.object, color)


def mesh(name, vertices, faces, color):
    data = bpy.data.meshes.new(name)
    data.from_pydata(vertices, [], faces)
    obj = bpy.data.objects.new(name, data)
    bpy.context.collection.objects.link(paint(obj, color))


def beacon(revised):
    x, y = -1, 0.5
    stripe = (0.02, 0.28, 0.41) if revised else RED
    tier(x, y, 0.95, 0.23, 0.92, IRON)
    for i in range(5):
        tier(x, y, 1.18 + i * 0.54, 0.54, 0.78 - 0.06 * i,
             stripe if i % 2 else CREAM, 0.72 - 0.06 * i)
    for z in (1.48, 2.55, 3.57):
        tier(x + 0.26, y - (0.75 - z * 0.07), z, 0.23, 0.105, IRON, sides=8)
    z = 3.88
    if revised:
        tier(x, y, z, 0.42, 0.63, stripe, 0.77)
        z += 0.42
    tier(x, y, z, 0.13, 0.87, IRON)
    tier(x, y, z + 0.13, 0.54, 0.44, (1, 0.47, 0.028))
    for i in range(8):
        tier(x + 0.45 * cos(i * tau / 8), y + 0.45 * sin(i * tau / 8),
             z + 0.13, 0.54, 0.035, IRON, sides=6)
    tier(x, y, z + 0.67, 0.44, 0.69, stripe, 0.075)
    tier(x, y, z + 1.11, 0.33, 0.04, IRON)


def headland():
    # A terraced volcanic island, skerries and a small lateen sailboat.
    tier(0, 0, -0.6, 0.6, 30, (0.012, 0.31, 0.42))
    tier(-1, 0.5, -0.1, 1.04, 2.13, IRON, 1.91)
    tier(-1, 0.5, 0.93, 0.08, 1.95, (0.29, 0.48, 0.1))
    for i in range(20):
        angle = i * tau / 20
        x, y = -1 + 2.1 * cos(angle), 0.5 + 2 * sin(angle)
        height = 0.65 + 0.28 * sin(i * 2.3)
        tier(x, y, -0.1, height, 0.66, (0.13, 0.17, 0.22), 0.42, 6)
        tier(x, y, height - 0.1, 0.04, 0.42, (0.51, 0.63, 0.21), sides=6)
    for x, y, scale in ((-3, -2, 0.48), (-2.3, -2.2, 0.24), (2, 2, 0.55), (2.6, 2, 0.27)):
        tier(x, y, -0.08, scale, scale, IRON, scale / 2, 6)
    for i in range(42):
        x, y = (i * 7.31 % 12) - 6, (i * 3.17 % 10) - 5
        tier(x, y, 0, 0.012, 0.22 + i % 4 * 0.09, (0.31, 0.73, 0.77)).scale.y = 0.105
    tier(2.15, -1.2, 0, 0.31, 0.78, RED, 1.06, 8).scale.y = 0.33
    tier(2.15, -1.2, 0.31, 1.75, 0.036, IRON)
    mesh("Sails", [(1.22, -1.2, 0.45), (2.08, -1.2, 0.45), (2.08, -1.2, 2.03),
                   (2.23, -1.2, 0.45), (3.02, -1.2, 0.45), (2.23, -1.2, 1.8)],
         [(0, 1, 2), (3, 4, 5)], CREAM)


def offshore():
    # Separate high-detail swell mesh for wide shots. The close-up never links it.
    n = 169
    vertices = [(i / 12, j / 12, 0.2 * sin(i / 5 + cos(j / 16)) + 0.04 * sin(j / 3))
                for j in range(n) for i in range(n)]
    faces = [(k, k + 1, k + n + 1, k + n) for k in range(n * (n - 1)) if k % n < n - 1]
    mesh("Swell", vertices, faces, (0.04, 0.26, 0.42))


def save(path):
    path.parent.mkdir(exist_ok=True, parents=True)
    bpy.ops.wm.save_as_mainfile(filepath=str(path), relative_remap=False, compress=True)


def build(root):
    root.mkdir()
    if (root.parent / "revised.blend").exists():
        raise FileExistsError("expected an empty work directory")
    for name, path, populate in (
        ("Headland", root / LIBRARIES["Headland"], headland),
        ("Swell", root / "sets/offshore.blend", offshore),
        ("Beacon", root / LIBRARIES["Beacon"], lambda: beacon(False)),
        ("Beacon", root.parent / "revised.blend", lambda: beacon(True)),
    ):
        bpy.ops.wm.read_factory_settings(use_empty=True)
        group = bpy.data.collections.new(name)
        bpy.context.scene.collection.children.link(group)
        layer = bpy.context.view_layer
        layer.active_layer_collection = layer.layer_collection.children[name]
        populate()
        save(path)

    bpy.ops.wm.read_factory_settings(use_empty=True)
    scene = bpy.context.scene
    for name, path in LIBRARIES.items():
        with bpy.data.libraries.load(str(root / path), link=True) as (_, data):
            data.collections = [name]
        scene.collection.children.link(data.collections[0])
    # Loading a later library can rebase earlier ones before the shot is saved.
    for name, path in LIBRARIES.items():
        scene.collection.children[name].library.filepath = "//../" + path
    bpy.ops.object.camera_add(location=(6, -14, 10))
    scene.camera = bpy.context.object
    look = Vector((0.2, 0, 2.26)) - scene.camera.location
    scene.camera.rotation_euler = look.to_track_quat("-Z", "Y").to_euler()
    scene.camera.data.type = "ORTHO"
    scene.camera.data.ortho_scale = 10.6
    bpy.ops.object.light_add(type="SUN", rotation=(0.6, -0.68, -0.1))
    bpy.context.object.data.energy = 3.0
    scene.world = bpy.data.worlds.new("Sky")
    scene.world.color = (0.43, 0.56, 0.74)
    scene.render.engine = "CYCLES"
    scene.cycles.device = "CPU"
    scene.cycles.samples, scene.cycles.seed, scene.cycles.max_bounces = 16, 41, 1
    scene.cycles.use_denoising = scene.cycles.use_adaptive_sampling = False
    scene.render.threads_mode, scene.render.threads = "FIXED", 1
    scene.render.resolution_x, scene.render.resolution_y, scene.render.resolution_percentage = 256, 192, 100
    scene.render.use_stamp_filename = scene.render.use_stamp_date = False
    scene.render.image_settings.file_format = "PNG"
    scene.render.image_settings.color_mode = "RGB"
    scene.view_settings.view_transform = "Standard"
    save(root / SHOT)


def render(root, pin, output):
    report = scan(root, Path(SHOT), pin)
    if report["issues"] or any(d["status"] != "present" for d in report["dependencies"]):
        raise RuntimeError("unresolved dependencies")
    for name in LIBRARIES:
        group = bpy.context.scene.collection.children[name]
        if not group.library or group.is_missing or not group.objects:
            raise RuntimeError(f"invalid linked collection {name}")
    output.with_suffix(".json").write_text(json.dumps(report))
    scene = bpy.context.scene
    if scene.render.engine != "CYCLES" or scene.cycles.device != "CPU":
        raise RuntimeError("expected Cycles CPU")
    scene.render.filepath = str(output.with_suffix(".png"))
    bpy.ops.render.render(write_still=True)
    image = bpy.data.images.load(scene.render.filepath)
    image.colorspace_settings.name = "Non-Color"
    rgb = np.asarray(image.pixels).reshape(192, 256, 4)[:, :, :3]
    np.rint(rgb[::-1] * 255).astype(np.uint8).tofile(output.with_suffix(".rgb"))


if __name__ == "__main__":
    if not bpy.app.background or bpy.app.online_access or bpy.context.preferences.filepaths.use_scripts_auto_execute:
        raise RuntimeError("expected headless offline Blender with autoexec disabled")
    action, directory, *args = sys.argv[sys.argv.index("--") + 1:]
    if action == "build":
        build(Path(directory))
    elif action == "render":
        render(Path(directory), args[0], Path(args[1]))
    else:
        raise ValueError(action)
