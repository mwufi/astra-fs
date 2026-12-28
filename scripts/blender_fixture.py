"""Compare Blender library selection, full loads and linked assets on real Linux FUSE.

Use an isolated Linux test environment with bpy, NumPy, mfusepy and fusermount3.
All Blender inputs are generated here. No user project or storage credentials are needed.
"""

import argparse
import hashlib
import json
import os
import platform
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

HERE = Path(__file__).resolve().parents[1]
TARGET = "Terrain_03"
TILE = "tiles/Terrain_03.blend"
PLAIN = "world.blend"
PACKED = "world-zstd.blend"
SHOT = "shot.blend"


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def fingerprint(obj):
    import numpy as np

    require(obj is not None and not obj.is_missing and obj.type == "MESH", "missing terrain")
    mesh = obj.data
    values = np.empty(len(mesh.vertices) * 3, dtype=np.float32)
    mesh.vertices.foreach_get("co", values)
    return [len(mesh.vertices), len(mesh.polygons), hashlib.sha256(values.tobytes()).hexdigest()]


def generate(src, side, count):
    import bpy
    import numpy as np

    bpy.ops.wm.read_factory_settings(use_empty=True)
    bpy.context.preferences.filepaths.save_version = 0
    (src / "tiles").mkdir(parents=True)
    coords = np.empty((side * side, 3), dtype=np.float32)
    grid = np.arange(side * side, dtype=np.int32).reshape(side, side)
    coords[:, 0] = grid.ravel() % side
    coords[:, 1] = grid.ravel() // side
    v0 = grid[:-1, :-1].ravel()
    loops = np.column_stack((v0, v0 + 1, v0 + side + 1, v0 + side)).ravel()
    starts = np.arange(0, len(loops), 4, dtype=np.int32)
    rng = np.random.default_rng(28307)
    expected = {}
    for index in range(count):
        name = f"Terrain_{index:02}"
        coords[:, 2] = rng.standard_normal(side * side, dtype=np.float32)
        mesh = bpy.data.meshes.new(name)
        mesh.vertices.add(len(coords))
        mesh.vertices.foreach_set("co", coords.ravel())
        mesh.loops.add(len(loops))
        mesh.loops.foreach_set("vertex_index", loops)
        mesh.polygons.add(len(starts))
        mesh.polygons.foreach_set("loop_start", starts)
        mesh.update(calc_edges=True)
        obj = bpy.data.objects.new(name, mesh)
        obj.location.x = index * (side - 1)
        bpy.context.collection.objects.link(obj)
        expected[name] = fingerprint(obj)
        require(expected[name][:2] == [side * side, (side - 1) ** 2], "invalid mesh size")
        bpy.data.libraries.write(str(src / "tiles" / (name + ".blend")), {obj}, compress=False)

    for name, compressed in [(PLAIN, False), (PACKED, True)]:
        bpy.ops.wm.save_as_mainfile(filepath=str(src / name), compress=compressed)
    with (src / PACKED).open("rb") as f:
        require(f.read(4) == bytes.fromhex("28b52ffd"), "expected Zstandard frames")
        f.seek(-4, os.SEEK_END)
        seekable = f.read(4) == bytes.fromhex("b1ea928f")
    bpy.ops.wm.read_factory_settings(use_empty=True)
    with bpy.data.libraries.load(str(src / TILE), link=True) as (_, linked):
        linked.objects = [TARGET]
    obj = linked.objects[0]
    require(fingerprint(obj) == expected[TARGET], "bad linked mesh")
    bpy.context.collection.objects.link(obj)
    obj.library.filepath = "//" + TILE
    bpy.ops.wm.save_as_mainfile(filepath=str(src / SHOT), compress=False, relative_remap=False)
    return dict(
        blender=bpy.app.version_string,
        numpy=np.__version__,
        target=TARGET,
        fingerprints=expected,
        seekable_zstd_footer=seekable,
    )


def inspect(root, op, name, expected):
    import bpy

    bpy.ops.wm.read_factory_settings(use_empty=True)
    file = str(root / name)
    start = time.monotonic()
    if op == "catalog":
        with bpy.data.libraries.load(file, link=True) as (data, _):
            names = sorted(data.objects)
        require(names == sorted(expected), "wrong object catalog")
        return dict(objects_listed=len(names), operation_ms=elapsed(start))
    if op == "link":
        with bpy.data.libraries.load(file, link=True) as (data, linked):
            require(TARGET in data.objects, "target missing in catalog")
            linked.objects = [TARGET]
        linked_obj = linked.objects[0]
        bpy.context.collection.objects.link(linked_obj)
    else:
        status = bpy.ops.wm.open_mainfile(filepath=file, load_ui=False, use_scripts=False)
        require(status == {"FINISHED"}, f"open failed: {status}")
    objects = list(bpy.context.scene.objects)
    if op == "missing":
        broken = [lib for lib in bpy.data.libraries if lib.is_missing]
        require(
            len(broken) == 1 and not (root / TILE).exists(),
            "opening the shot alone should have revealed a missing library",
        )
        return dict(missing_libraries=len(broken), operation_ms=elapsed(start))
    selected = {TARGET: expected[TARGET]} if op == "link" or name == SHOT else expected
    require({o.name: fingerprint(o) for o in objects} == selected, "mesh data mismatch")
    if name == SHOT:
        link = objects[0].library
        require(link is not None and not link.is_missing, "library did not load")
        require(
            Path(bpy.path.abspath(link.filepath)).resolve() == (root / TILE).resolve(),
            "linked asset did not resolve within this workspace",
        )
    return dict(meshes_verified=len(objects), operation_ms=elapsed(start))


def elapsed(start):
    return round((time.monotonic() - start) * 1000, 3)


def worker(root, request):
    # Each operation gets a fresh Blender process and no prior asset state.
    args = [
        sys.executable,
        "-I",
        "-B",
        str(Path(__file__).resolve()),
        "_worker",
        str(root / "response.json"),
        json.dumps(request),
    ]
    env = {k: v for k, v in os.environ.items() if not k.startswith(("AWS_", "DRIFT_", "ROOT_"))}
    response = subprocess.run(args, capture_output=True, timeout=240, check=False, env=env)
    if response.returncode:
        raise RuntimeError(
            f"Blender worker {response.returncode}: {(response.stdout + response.stderr)[-3000:]!r}"
        )
    return json.loads((root / "response.json").read_text())


@contextmanager
def mounted(binary, store, mount, env, prefetch, log):
    cmd = [
        sys.executable,
        HERE / "bridges/mount.py",
        "--bin",
        binary,
        "--store",
        store,
        "mount",
        "main",
        mount,
        "--stats",
    ]
    if prefetch:
        cmd.append("--prefetch-packs")
    proc = subprocess.Popen(cmd, env=env, stderr=log, stdout=subprocess.DEVNULL)
    try:
        deadline = time.monotonic() + 60
        while proc.poll() is None and not os.path.ismount(mount) and time.monotonic() < deadline:
            time.sleep(0.02)
        if not os.path.ismount(mount):
            log.seek(0)
            raise RuntimeError(f"mount failed: {log.read()[-1000:]!r}")
        yield
        subprocess.run(["fusermount3", "-u", mount], check=True, timeout=15)
        require(proc.wait(timeout=45) == 0, "mount failed on shutdown")
    finally:
        if os.path.ismount(mount):
            subprocess.run(["fusermount3", "-uz", mount], check=True, timeout=15)
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=10)


@contextmanager
def backend(root, gateway):
    env = {k: v for k, v in os.environ.items() if not k.startswith(("AWS_", "DRIFT_", "ROOT_"))}
    if not gateway:
        yield dict(env, DRIFT_STORE=str(root / "objects")), "directory"
        return

    import boto3
    from botocore.config import Config

    store = root / "objects"
    store.mkdir()
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        host, port = sock.getsockname()
        address = f"{host}:{port}"
    endpoint = f"http://{address}"
    access, secret = "astra-lab", secrets.token_hex(24)
    version = subprocess.check_output(
        [gateway, "--version"], env=env, text=True, timeout=10
    ).strip()
    server = subprocess.Popen(
        [gateway, "-p", address, "--max-connections", "32", "--max-requests", "64", "posix", store],
        env=dict(env, ROOT_ACCESS_KEY_ID=access, ROOT_SECRET_ACCESS_KEY=secret),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        deadline = time.monotonic() + 30
        while True:
            require(server.poll() is None, f"gateway exited with code {server.returncode}")
            try:
                with socket.create_connection((host, port), timeout=1):
                    break
            except OSError:
                require(time.monotonic() < deadline, "gateway did not start within 30 seconds")
                time.sleep(0.1)
        client = boto3.Session(
            aws_access_key_id=access, aws_secret_access_key=secret, region_name="us-east-1"
        ).client(
            "s3",
            endpoint_url=endpoint,
            config=Config(
                proxies={}, connect_timeout=2, read_timeout=5, retries={"total_max_attempts": 4}
            ),
        )
        try:
            require(server.poll() is None, "gateway failed to start")
            client.create_bucket(Bucket="astra-assets")
        finally:
            client.close()
        require(server.poll() is None, "gateway exited during startup")
        yield (
            dict(
                env,
                DRIFT_STORE="s3://astra-assets/fixture",
                DRIFT_S3_BRIDGE=str(HERE / "store/s3_bridge.py"),
                AWS_ACCESS_KEY_ID=access,
                AWS_SECRET_ACCESS_KEY=secret,
                AWS_CONFIG_FILE=os.devnull,
                AWS_SHARED_CREDENTIALS_FILE=os.devnull,
                AWS_DEFAULT_REGION="us-east-1",
                AWS_EC2_METADATA_DISABLED="true",
                AWS_ENDPOINT_URL_S3=endpoint,
                NO_PROXY="127.0.0.1",
                no_proxy="127.0.0.1",
            ),
            version,
        )
    finally:
        if server.poll() is None:
            server.terminate()
            try:
                server.wait(timeout=10)
            except subprocess.TimeoutExpired:
                server.kill()
                server.wait(timeout=5)


def benchmark(args, root, env, backend_name):
    binary = Path(args.binary).resolve(strict=True)
    require(Path("/dev/fuse").is_char_device() and shutil.which("fusermount3"), "requires FUSE 3")
    src = root / "src"
    data = worker(root, dict(op="create", root=str(src), side=args.side, count=args.tiles))
    expected = data.pop("fingerprints")
    data.update(
        backend=backend_name,
        kernel=platform.release(),
        arch=platform.machine(),
        binary_sha256=hashlib.sha256(binary.read_bytes()).hexdigest(),
        vertices_per_mesh=args.side**2,
        quads_per_mesh=(args.side - 1) ** 2,
        tile_count=args.tiles,
        fixture_seed=28307,
        bytes_by_file={
            str(p.relative_to(src)): p.stat().st_size for p in sorted(src.rglob("*")) if p.is_file()
        },
        stats="Native logical reads including metadata. Fresh Blender process and mount. "
        "Operation time includes asset checks, excludes import, mount and unmount.",
        mount_runs=[],
        checkouts=[],
    )
    base = subprocess.check_output([binary, "push", src], env=env, text=True, timeout=180).strip()
    subprocess.run(
        [binary, "verify", base], env=env, check=True, stdout=subprocess.DEVNULL, timeout=180
    )
    # A link resolving against the source would invalidate the experiment.
    shutil.rmtree(src)
    cases = [(op, name) for name in [PLAIN, PACKED] for op in ["catalog", "link", "open"]]
    cases.append(("open", SHOT))
    mnt = root / "mnt"
    mnt.mkdir()
    for op, name in cases:
        cache = root / "cache" / (name + "." + op)
        modes = ["ranges", "packs", "cold-cache", "warm-cache"] if args.all_modes else ["ranges"]
        for mode in modes:
            run_env = dict(env)
            if mode in ("cold-cache", "warm-cache"):
                run_env["DRIFT_CACHE"] = str(cache)
            with tempfile.TemporaryFile() as log:
                with mounted(binary, env["DRIFT_STORE"], mnt, run_env, mode == "packs", log):
                    evidence = worker(
                        root, dict(op=op, root=str(mnt), name=name, expected=expected)
                    )
                log.seek(0)
                reports = [json.loads(line) for line in log if line.startswith(b"{")]
            require(len(reports) == 1, "expected a single native reader")
            row = dict(file=name, operation=op, mode=mode, **reports[0], **evidence)
            data["mount_runs"].append(row)
            print(name, op, mode, row["gets"], row["get_bytes"], file=sys.stderr, flush=True)
    for paths in [[SHOT], [SHOT, TILE], [PLAIN], [PACKED]]:
        dest = root / "selected"
        flags = [value for p in paths for value in ["--only", p]]
        result = subprocess.run(
            [binary, "--stats", "checkout", base, dest, *flags],
            env=env,
            check=True,
            capture_output=True,
            timeout=180,
        )
        files = sorted(str(p.relative_to(dest)) for p in dest.rglob("*") if p.is_file())
        require(files == sorted(paths), f"unexpected checkout: {files}")
        op = "missing" if paths == [SHOT] else "open"
        evidence = worker(root, dict(op=op, root=str(dest), name=paths[0], expected=expected))
        data["checkouts"].append(
            dict(selection=paths, **json.loads(result.stderr.splitlines()[-1]), **evidence)
        )
        shutil.rmtree(dest)
    return data


if __name__ == "__main__":
    if sys.argv[1:2] == ["_worker"]:
        request = json.loads(sys.argv[3])
        source = Path(request.pop("root"))
        action = request.pop("op")
        if action == "create":
            result = generate(source, **request)
        else:
            result = inspect(source, action, **request)
        Path(sys.argv[2]).write_text(json.dumps(result))
    else:
        parser = argparse.ArgumentParser(description=__doc__)
        parser.add_argument("binary")
        parser.add_argument("--tiles", type=int, default=8)
        parser.add_argument("--side", type=int, default=512)
        parser.add_argument("--all-modes", action="store_true")
        parser.add_argument(
            "--gateway", type=Path, help="launch this trusted VersityGW executable on loopback"
        )
        args = parser.parse_args()
        if not 4 <= args.tiles <= 16 or not 32 <= args.side <= 512:
            parser.error("choose 4..16 tiles and 32..512 vertices per side")
        with tempfile.TemporaryDirectory() as tmp:
            gateway = args.gateway.resolve(strict=True) if args.gateway else None
            with backend(Path(tmp), gateway) as (env, name):
                print(json.dumps(benchmark(args, Path(tmp), env, name), indent=2))
