"""Measure v1 reuse across a Blender save after changing one mesh vertex.

Use the optional bpy experiment environment. Only generated assets and a private
directory store are used. Each save and cold reopen uses a fresh Blender process.
"""

import argparse
import hashlib
import json
import os
import platform
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from blender_fixture import PACKED, PLAIN, SHOT, TARGET, TILE, fingerprint, require, worker


def edit(root, name, output):
    import bpy

    bpy.ops.wm.read_factory_settings(use_empty=True)
    bpy.context.preferences.filepaths.save_version = 0
    bpy.context.preferences.filepaths.use_scripts_auto_execute = False
    if name == TILE:
        with bpy.data.libraries.load(str(root / name), link=False) as (_, loaded):
            loaded.objects = [TARGET]
        obj = loaded.objects[0]
    else:
        result = bpy.ops.wm.open_mainfile(
            filepath=str(root / name), load_ui=False, use_scripts=False
        )
        require(result == {"FINISHED"}, "failed to open original")
        obj = bpy.data.objects[TARGET]
    before = fingerprint(obj)
    vertex = len(obj.data.vertices) // 2
    obj.data.vertices[vertex].co.z += 0.5
    obj.data.update()
    after = fingerprint(obj)
    require(before[:2] == after[:2] and before[2] != after[2], "vertex was not changed")
    if name == TILE:
        bpy.data.libraries.write(str(output), {obj}, compress=False)
    else:
        result = bpy.ops.wm.save_as_mainfile(filepath=str(output), compress=(name == PACKED))
        require(result == {"FINISHED"}, "failed to save edit")
    output.with_suffix(".json").write_text(json.dumps(dict(before=before, after=after)))


def exercise(binary, root, side, tiles):
    src = root / "src"
    env = {k: v for k, v in os.environ.items() if not k.startswith(("DRIFT_", "AWS_"))}
    report = worker(root, dict(op="create", root=str(src), side=side, count=tiles))
    original = report.pop("fingerprints")
    report.update(
        binary_sha256=hashlib.sha256(binary.read_bytes()).hexdigest(),
        kernel=platform.release(),
        arch=platform.machine(),
        vertices_per_mesh=side * side,
        tile_count=tiles,
        stats="Fresh child branch per layout. One vertex moved 0.5 in Z. Reuse counts logical "
        "bytes in the new file whose chunk IDs exist in the prior file. Native replace "
        "counters include metadata and origin verification. No application disk cache.",
        cases=[],
    )

    def run(*args):
        p = subprocess.run(
            [binary, "--store", root / "store", "--stats", *args],
            env=env,
            capture_output=True,
            check=True,
            timeout=180,
        )
        return p.stdout.decode().strip(), json.loads(p.stderr.splitlines()[-1])

    def entry(pin, path):
        return json.loads(run("stat", pin, path)[0])[path]

    base = run("push", src)[0]
    run("verify", base)
    edited = None
    for i, path in enumerate([PLAIN, PACKED, TILE]):
        branch = f"layout-{i}"
        run("fork", base, branch)
        old = entry(base, path)
        output = root / f"save-{i}.blend"
        subprocess.run(
            [sys.executable, "-I", "-B", __file__, "_edit", src, path, output],
            env=env,
            check=True,
            capture_output=True,
            timeout=180,
        )
        check = json.loads(output.with_suffix(".json").read_text())
        require(check["before"] == original[TARGET], "original mesh changed")
        if edited is None:
            edited = check["after"]
        require(check["after"] == edited, "inequivalent geometry")
        candidate, stats = run("replace", path, output, "-b", branch, "--base", base)
        new = entry(candidate, path)
        ids = {loc[0] for loc in old["chunks"]}
        matched = [loc for loc in new["chunks"] if loc[0] in ids]
        require(
            json.loads(run("diff", base, candidate, "--json")[0]) == [{"op": "M", "path": path}],
            "changed unrelated paths",
        )
        report["cases"].append(
            dict(
                path=path,
                original_bytes=old["size"],
                saved_bytes=new["size"],
                original_chunks=len(old["chunks"]),
                saved_chunks=len(new["chunks"]),
                reused_chunks=len(matched),
                reused_bytes=sum(loc[1] for loc in matched),
                replace=stats,
                saved_sha256=hashlib.sha256(output.read_bytes()).hexdigest(),
                candidate=candidate,
            )
        )
        output.unlink()
    shutil.rmtree(src)
    expected = dict(original)
    expected[TARGET] = edited
    for i, case in enumerate(report["cases"]):
        dest = root / f"restore-{i}"
        path, pin = case["path"], case["candidate"]
        run("verify", pin, "--history")
        extras = ["--only", SHOT] if path == TILE else []
        _, case["checkout"] = run("checkout", pin, dest, "--only", path, *extras)
        require(
            hashlib.sha256((dest / path).read_bytes()).hexdigest() == case["saved_sha256"],
            "changed file mismatch",
        )
        inspected = worker(
            root,
            dict(op="open", root=str(dest), name=SHOT if path == TILE else path, expected=expected),
        )
        case["meshes_verified"] = inspected["meshes_verified"]
        shutil.rmtree(dest)
    require(run("head", "main")[0] == base, "parent advanced")
    report["edited_vertices_sha256"] = edited[2]
    return report


if __name__ == "__main__":
    if sys.argv[1:2] == ["_edit"]:
        edit(Path(sys.argv[2]), sys.argv[3], Path(sys.argv[4]))
    else:
        parser = argparse.ArgumentParser(description=__doc__)
        parser.add_argument("binary", type=Path)
        parser.add_argument("--side", type=int, default=512)
        parser.add_argument("--tiles", type=int, default=8)
        args = parser.parse_args()
        if not (32 <= args.side <= 512 and 4 <= args.tiles <= 16):
            parser.error("choose 4..16 tiles and 32..512 vertices per side")
        with tempfile.TemporaryDirectory() as tmp:
            print(
                json.dumps(
                    exercise(args.binary.resolve(strict=True), Path(tmp), args.side, args.tiles),
                    indent=2,
                )
            )
