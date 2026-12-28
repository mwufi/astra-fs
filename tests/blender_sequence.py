#!/usr/bin/env python3
"""Run a declared three-frame job offline with python3 -I -B tests/blender_sequence.py ./drift."""

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
from blender_render import MODEL, SCRIPTS, SHOT, SIDE, generate, mounted, require

TASK = "render-job.json"
FRAMES = {101: "models/tile-0001.png", 102: "models/tile-0002.png", 103: "models/tile-0003.png"}


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def open_blend(path):
    import bpy

    bpy.ops.wm.read_factory_settings(use_empty=True)
    prefs = bpy.context.preferences.filepaths
    prefs.save_version = 0
    prefs.use_scripts_auto_execute = False
    result = bpy.ops.wm.open_mainfile(filepath=str(path), load_ui=False, use_scripts=False)
    require(result == {"FINISHED"}, "scene open failed")
    return bpy.context.scene


def image_node(orb):
    nodes = orb.data.materials[0].node_tree.nodes
    return next(node for node in nodes if node.type == "TEX_IMAGE")


def make_project(src):
    import bpy

    generate(src)
    open_blend(src / MODEL)
    image = bpy.data.images.new("animation", width=8, height=8)
    image.file_format = "PNG"
    colors = [(1, 0, 0, 1), (0, 1, 0, 1), (0, 0, 1, 1)]
    for i in range(5):
        image.filepath_raw = str(src / f"models/tile-{i + 1:04}.png")
        pattern = [(j + j // 8) % 2 if i < 3 else j % 2 for j in range(64)]
        image.pixels = [v for phase in pattern for v in colors[(i + phase) % 3]]
        image.save()
    bpy.data.images.remove(image)
    node = image_node(bpy.data.objects["Orb"])
    node.image.filepath = "//tile-0001.png"
    node.image.source = "SEQUENCE"
    node.image_user.frame_duration = 5
    node.image_user.frame_start = 101
    node.image_user.use_auto_refresh = True
    bpy.ops.wm.save_as_mainfile(filepath=str(src / MODEL), compress=True, relative_remap=False)

    scene = open_blend(src / SHOT)
    scene.frame_start, scene.frame_end = 101, 105
    scene.frame_set(101)
    bpy.ops.wm.save_as_mainfile(filepath=str(src / SHOT), compress=True, relative_remap=False)
    # An explicit operator declaration for this job, versioned alongside the five-frame scene.
    job = {
        "schema": 1,
        "entry": SHOT,
        "frames": FRAMES,
        "engine": "Cycles CPU",
        "samples": 4,
        "sha256": {name: digest(src / name) for name in [SHOT, MODEL, *FRAMES.values()]},
    }
    (src / TASK).write_text(json.dumps(job, sort_keys=True))


def render(tree, out):
    import bpy

    job = json.loads((tree / TASK).read_text())
    frames = {int(key): value for key, value in job["frames"].items()}
    require(frames == FRAMES and job["entry"] == SHOT, "unexpected job")
    scene = open_blend(tree / job["entry"])
    require(scene.render.engine == "CYCLES" and scene.cycles.device == "CPU", "wrong engine")
    require(scene.cycles.samples == job["samples"], "wrong sample count")
    out.mkdir()
    evaluated = {}
    for index, (frame, expected) in enumerate(sorted(frames.items())):
        scene.frame_set(frame)
        orb = scene.objects["Orb"].evaluated_get(bpy.context.evaluated_depsgraph_get())
        node = image_node(orb)
        path = node.image.filepath_from_user(image_user=node.image_user)
        evaluated[frame] = str(Path(path).resolve().relative_to(tree))
        require(evaluated[frame] == expected, f"frame {frame} evaluated to {path}")
        scene.render.filepath = str(out / f"{frame}.png")
        require(bpy.ops.render.render(write_still=True) == {"FINISHED"}, "render failed")
        decoded = bpy.data.images.load(scene.render.filepath)
        decoded.colorspace_settings.name = "Non-Color"
        rgb = np.asarray(decoded.pixels).reshape(SIDE * SIDE, 4)[:, :3]
        bright = (rgb > 0.9).sum(axis=0)
        # Each frame uses a different pair of primary colors. A frozen texture must fail.
        require(np.array_equal(bright > 500, np.roll([True, True, False], index)), bright)
        np.rint(rgb * 255).astype(np.uint8).tofile(out / f"{frame}.rgb")
    (out / "evaluated.json").write_text(json.dumps(evaluated))


def check_inputs(root, hashes):
    missing, changed = [], []
    for name, expected in hashes.items():
        path = root / name
        if path.is_symlink() or not path.is_file():
            missing.append(name)
        elif digest(path) != expected:
            changed.append(name)
    return {"missing": missing, "changed": changed}


def exercise(binary, work):
    env = {k: v for k, v in os.environ.items() if not k.startswith("DRIFT_")}
    python = [sys.executable, "-I", "-B"]
    src, store, mnt = (work / name for name in ("src", "store", "mnt"))
    cli = [binary, "--store", store]

    def run(*args, status=0):
        p = subprocess.run(args, env=env, capture_output=True, timeout=120, check=False)
        require(p.returncode == status, f"{args} failed: {(p.stdout + p.stderr)[-2500:]!r}")
        return p.stdout.strip()

    run(*python, __file__, "_generate", src)
    job_digest = digest(src / TASK)
    source_paths = {str(p.relative_to(src)) for p in src.rglob("*") if p.is_file()}
    textures = {digest(p) for p in (src / "models").glob("tile-*.png")}
    require(len(textures) == 5, "expected five different source textures")
    full, offline = work / "full", work / "offline"
    run(*python, __file__, "_render", src, full)
    pin = run(*cli, "push", src).decode()
    shutil.rmtree(src)
    run(*cli, "verify", pin)
    mnt.mkdir()
    with tempfile.TemporaryFile() as log:
        with mounted(binary, store, mnt, env, False, log):
            require(os.statvfs(mnt).f_flag & os.ST_RDONLY, "expected a read-only mount")
            require(digest(mnt / TASK) == job_digest, "wrong job declaration")
            job = json.loads((mnt / TASK).read_text())
            scan = run(*python, SCRIPTS / "blender_inputs.py", mnt, SHOT, "--commit", pin, status=3)
        log.seek(0)
        require(f"pinned {pin}".encode() in log.read().splitlines(), "unexpected pin")
    report = json.loads(scan)
    require(report["paths"] == sorted([SHOT, MODEL]) and not report["issues"], report)
    flags = [row for row in report["dependencies"] if row["status"] != "present"]
    require(len(flags) == 1 and flags[0].get("source") == "SEQUENCE", flags)
    require(flags[0]["status"] == "unsupported" and not report["offline_verified"], flags)
    require(flags[0]["owner"] == MODEL and flags[0]["path"] == FRAMES[101], flags)
    hashes = {TASK: job_digest, **job["sha256"]}
    omitted = sorted(source_paths - hashes.keys())
    require({"models/tile-0004.png", "models/tile-0005.png"}.issubset(omitted), omitted)

    def checkout(dest, names):
        options = [arg for name in sorted(names) for arg in ("--only", name)]
        run(*cli, "checkout", pin, dest, *options)
        actual = {str(p.relative_to(dest)) for p in dest.rglob("*") if p.is_file()}
        require(actual == set(names), "checkout included the wrong files")

    late = FRAMES[103]
    incomplete = work / "incomplete"
    checkout(incomplete, set(hashes) - {late})
    missing = check_inputs(incomplete, hashes)
    require(missing == {"missing": [late], "changed": []}, missing)
    shutil.copyfile(incomplete / FRAMES[101], incomplete / late)
    changed = check_inputs(incomplete, hashes)
    require(changed == {"missing": [], "changed": [late]}, changed)
    shutil.rmtree(incomplete)

    selected = work / "selected"
    checkout(selected, hashes)
    require(not any(check_inputs(selected, hashes).values()), "declared inputs failed preflight")
    shutil.rmtree(store)
    require(not os.path.ismount(mnt) and not src.exists() and not store.exists(), "still online")
    run(*python, __file__, "_render", selected, offline)
    results = []
    for frame in FRAMES:
        before, after = full / f"{frame}.rgb", offline / f"{frame}.rgb"
        require(before.read_bytes() == after.read_bytes(), f"frame {frame} decoded RGB mismatch")
        results.append(
            {"frame": frame, "rgb_sha256": digest(after), "identical_pixels": SIDE * SIDE}
        )
    require(len({row["rgb_sha256"] for row in results}) == len(FRAMES), "repeated image")
    return {
        "binary_sha256": digest(binary),
        "blender": report["blender"],
        "commit": pin,
        "declared": job,
        "scanner": {"exit_code": 3, "flagged": flags[0], "offline_verified": False},
        "selected": sorted(hashes),
        "omitted": omitted,
        "rejected": [missing, changed],
        "evaluated": json.loads((offline / "evaluated.json").read_text()),
        "frames": results,
    }


if __name__ == "__main__":
    if sys.argv[1:2] == ["_generate"]:
        make_project(Path(sys.argv[2]))
    elif sys.argv[1:2] == ["_render"]:
        render(Path(sys.argv[2]), Path(sys.argv[3]))
    else:
        binary = Path(sys.argv[1]).resolve(strict=True)
        with tempfile.TemporaryDirectory() as tmp:
            print(json.dumps(exercise(binary, Path(tmp)), indent=2))
