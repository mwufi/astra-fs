"""Benchmark two linked, generated worlds against a local Blood CLI.

Run python3 -IB tests/bench_asset_workset.py ./drift. No renderer or service required.
"""

import argparse
import hashlib
import json
import os
import platform
import posixpath
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from bridges.cloud.origin import content_id

SHOTS = {"lookout": (10, 11, 21), "district": (10, 11, 12, 21)}
SHARED = "textures/beacon.ppm"
DECOY = "shots/beacon.ppm"


def require(ok, message):
    if not ok:
        raise RuntimeError(message)


def pixels(seed):
    return b"P6\n512 512\n255\n" + hashlib.shake_256(seed.encode()).digest(512 * 512 * 3)


def generate(src):
    """Tiny ASCII layers and incompressible RGB maps. Only generated @paths@ are parsed."""
    def write(name, body):
        path = src / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(body if isinstance(body, bytes) else body.encode())

    def layer(name, body):
        write(name, '#usda 1.0\n( defaultPrim = "Root" )\ndef Xform "Root"\n{\n' + body + '}\n')

    def link(name, target):
        return f'    def Xform "{name}" ( prepend references = @{target}@ ) {{}}\n'

    write(SHARED, pixels("beacon"))
    write(DECOY, pixels("decoy"))
    layer("models/beacon.usda", '''    def Cube "Beacon" {
        custom asset colorMap = @../textures/beacon.ppm@
    }
''')
    for tile in range(40):
        name = f"tiles/{tile:02d}"
        write(f"{name}/stone.ppm", pixels(name))
        layer(f"{name}/ground.usda", f'''    double3 xformOp:translate = ({tile % 8}, 0, {tile // 8})
    uniform token[] xformOpOrder = ["xformOp:translate"]
    def Mesh "Ground" {{
        point3f[] points = [(0,0,0), (0,0,1), (1,0,1), (1,0,0)]
        int[] faceVertexCounts = [4]
        int[] faceVertexIndices = [0, 1, 2, 3]
        custom asset colorMap = @./stone.ppm@
    }}
''' + link("Marker", "../../models/beacon.usda"))
    for name, tiles in SHOTS.items():
        layer(f"shots/{name}.usda", "".join(
            link(f"T{n}", f"../tiles/{n:02d}/ground.usda") for n in tiles
        ))
    for path in [*src.rglob("*"), src]:
        path.chmod(0o700 if path.is_dir() else 0o600)
        os.utime(path, (1_700_000_000, 1_700_000_000))


def manifest(src, index):
    files = {}
    for path in sorted(src.rglob("*")):
        if not path.is_file():
            continue
        name, data = path.relative_to(src).as_posix(), path.read_bytes()
        row = index[name]
        require(len(data) == row["size"], name)
        info = dict(bytes=len(data), sha256=hashlib.sha256(data).hexdigest(), content_id=content_id(row))
        if path.suffix == ".usda":
            info["links"] = {raw: posixpath.normpath(posixpath.join(posixpath.dirname(name), raw))
                             for raw in re.findall(r"@([^@]+)@", data.decode())}
        files[name] = info
    return files


def closure(files, root):
    done, active = set(), set()

    def visit(name):
        if name in done:
            return
        require(name in files and name not in active, f"missing or cyclic dependency {name}")
        active.add(name)
        for target in files[name].get("links", {}).values():
            visit(target)
        active.remove(name)
        done.add(name)

    visit(root)
    return sorted(done)


def only(paths):
    return [arg for path in paths for arg in ("--only", path)]


def benchmark(binary, work, trials):
    src, store = work / "src", work / "store"
    env = {"DRIFT_STORE": str(store), "TMPDIR": str(work), "PATH": os.defpath}
    observations = {}

    def run(*args, status=0):
        start = time.perf_counter_ns()
        p = subprocess.run(args, env=env, capture_output=True, text=True, timeout=120)
        ms = (time.perf_counter_ns() - start) / 1e6
        require(p.returncode == status, f"{args[0]} returned {p.returncode}: {p.stderr}")
        return p.stdout.strip(), p.stderr.strip(), ms

    def tool(name, *args, status=0):
        result, _, ms = run(sys.executable, "-IB", ROOT / "scripts" / name, "--bin", binary,
                            *args, status=status)
        return json.loads(result), ms

    def measure(label, *args):
        value, err, ms = run(binary, "--stats", *args)
        stats = json.loads(err.splitlines()[-1])
        seen = observations.setdefault(label, dict(stats=stats, ms=[]))
        require(seen["stats"] == stats, f"{label} counters varied")
        seen["ms"].append(round(ms, 3))
        return value

    generate(src)
    pin = measure("push", "push", src)
    index = json.loads(measure("index", "index", pin))
    files = manifest(src, index)
    shutil.rmtree(src)
    plans = {}
    for name, tiles in SHOTS.items():
        root = f"shots/{name}.usda"
        paths = closure(files, root)
        expected = {root, "models/beacon.usda", SHARED}
        expected.update(f"tiles/{tile:02d}/{file}" for tile in tiles for file in ("ground.usda", "stone.ppm"))
        require(set(paths) == expected, f"wrong dependencies for {name}")
        plan, ms = tool("checkout_plan.py", pin, *only(paths))
        require(plan["paths"] == paths, "unexpected plan")
        plan.update(root=root, planning_ms=round(ms, 3))
        plans[name] = plan

    def checkout(label, name, cache, revision=pin, updated=None, reuse=None):
        paths = plans[name]["paths"] if name else sorted(files)
        shared = set(paths).intersection(plans["lookout"]["paths"]) if reuse else set()
        flags = only(p for p in paths if p not in shared) if name else []
        dest = cache.parent / f"{label}-export"
        start = time.perf_counter_ns()
        value = measure(label, "checkout", revision, dest, *flags, "--cache", cache)
        require(value == revision, "checkout moved off pin")
        if reuse:
            # Control only. Reuse an isolated, verified export at exactly the same pin.
            require(revision == pin, "cannot reuse across pins")
            for path in sorted(shared):
                (dest / path).parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(reuse / path, dest / path)
            elapsed = (time.perf_counter_ns() - start) / 1e6
            observations[label].setdefault("with_copy_ms", []).append(round(elapsed, 3))
        actual = {p.relative_to(dest).as_posix() for p in dest.rglob("*") if p.is_file()}
        require(actual == set(paths), "checkout file set differs")
        for path in paths:
            expected = updated if updated and path == SHARED else files[path]["sha256"]
            require(hashlib.sha256((dest / path).read_bytes()).hexdigest() == expected, path)
        return dest

    for trial in range(trials):
        with tempfile.TemporaryDirectory(dir=work) as temp:
            folder = Path(temp)
            packs = folder / "packs"
            if trial % 2 == 0:
                checkout("full", None, folder / "full")
            # Alternate which expansion goes first. Each gets an independent cache.
            for method in (("expand", "delta") if trial % 2 else ("delta", "expand")):
                cache = folder / method
                if method == "expand":
                    checkout("lookout", "lookout", cache)
                    checkout("hot", "lookout", cache)
                    checkout("expand", "district", cache)
                else:
                    source = checkout("prime", "lookout", cache)
                    checkout("delta", "district", cache, reuse=source)
            checkout("district", "district", folder / "district")
            flags = only(plans["lookout"]["paths"])
            require(measure("prefetch", "prefetch", pin, *flags, "--cache", packs) == pin, "prefetch")
            checkout("prefetched", "lookout", packs)
            if trial % 2:
                checkout("full", None, folder / "full")

    for name, plan in plans.items():
        stats = observations[name]["stats"]
        require(all(stats[k] == v for k, v in plan["cold_total"].items()), "cold plan differs")
    for name in ("hot", "prefetched"):
        require(observations[name]["stats"]["gets"] == 0, f"{name} missed cache")

    # Compare a complete input record to one that watches just the shot.
    paths = plans["lookout"]["paths"]
    record, _ = tool("read_set.py", "record", pin, *[v for p in paths for v in ("--read", p)])
    saved = work / "inputs.json"
    saved.write_text(json.dumps(record))
    edit, cache = work / "change.ppm", work / "review"
    checkout("review", "lookout", cache)
    edit.write_bytes(pixels("unused"))
    outside = measure("replace_outside", "replace", DECOY, edit, "--base", pin)
    clean, _ = tool("read_set.py", "check", pin, outside, saved)
    require(clean["status"] == "clean", "unrelated texture invalidated the shot")
    checkout("after_outside", "lookout", cache, outside)

    edit.write_bytes(pixels("changed"))
    tip = measure("replace_shared", "replace", SHARED, edit, "--base", outside)
    stale, _ = tool("read_set.py", "check", pin, tip, saved, status=3)
    require([(c["path"], c["reason"]) for c in stale["changes"]] == [(SHARED, "content")],
            "missed a nested texture edit")
    shot, _ = tool("read_set.py", "record", pin, "--read", plans["lookout"]["root"])
    saved.write_text(json.dumps(shot))
    missed, _ = tool("read_set.py", "check", pin, tip, saved)
    require(missed["status"] == "clean", "unexpected root edit")
    changed = hashlib.sha256(edit.read_bytes()).hexdigest()
    edit.write_bytes(pixels("losing edit"))
    _, err, _ = run(binary, "replace", SHARED, edit, "--base", outside, status=3)
    require("conflict" in err and run(binary, "head", "main")[0] == tip, "stale writer advanced head")
    checkout("after_shared", "lookout", cache, tip, changed)
    checkout("return_to_pin", "lookout", cache)
    require(observations["return_to_pin"]["stats"]["gets"] == 0, "original pin lost")
    run(binary, "verify", tip)

    packs = {}
    for name, plan in plans.items():
        for path in plan["paths"]:
            for _, size, pack, offset, total, _ in index[path]["chunks"]:
                item = packs.setdefault(pack, dict(bytes=total))
                item.setdefault(name, set()).add((offset, size))
    for item in packs.values():
        for name in plans:
            item[name] = sum(size for _, size in item.get(name, ()))

    for sample in observations.values():
        sample["median_ms"] = round(statistics.median(sample["ms"]), 3)
    delta = observations["delta"]
    delta["median_with_copy_ms"] = round(statistics.median(delta["with_copy_ms"]), 3)
    return dict(
        platform=f"{platform.system()} {platform.machine()}", python=platform.python_version(),
        binary_sha256=hashlib.sha256(binary.read_bytes()).hexdigest(), version=run(binary, "--version")[0],
        trials=trials, pin=pin, logical_bytes=sum(f["bytes"] for f in files.values()),
        plans=plans, packs=packs, measurements=observations, unrelated=clean, nested=stale,
        stale_writer="conflict", root_only=missed, files=files,
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary", type=Path)
    parser.add_argument("--trials", type=int, default=5)
    args = parser.parse_args()
    if args.trials < 1:
        parser.error("--trials must be positive")
    with tempfile.TemporaryDirectory() as temp:
        report = benchmark(args.binary.resolve(strict=True), Path(temp).resolve(), args.trials)
    print(json.dumps(report, indent=2))
