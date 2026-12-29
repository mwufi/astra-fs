"""Measure cross-client and cross-pin frame reuse through the desktop socket.

python3 -IB tests/bench_reuse_frames.py --bin ./drift [--read-bytes 4096]

Each case starts a fresh gateway. Agent and viewer read the same original
range, viewer and agent read the child, then agent revisits the original.
The 4 KiB probe covers the exact inside edit. Both edits use drift patch.
Counts are successful pack GETs and payload bytes at the in-memory S3 SDK.
Setup, fixture verification, metadata and local player caches are excluded.
"""

import argparse
import contextlib
import io
import json
import os
import random
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "tests"), str(ROOT / "mac/Local"), str(ROOT)]
from bench_patch_worker import manifest
from bench_r2_native import BUCKET, PREFIX, MemorySDK
from bench_scrub import gateway, require
from reference.driftfs.layout import FRAME, Packer
from reference.driftfs.repo import Repo
from reference.driftfs.store import S3Store
from scripts import astra, astra_auth

SIZE = 8 * FRAME
EDIT = 4096
START = 2 * FRAME
INSIDE = START + FRAME // 2
MOVIE = "clip.mov"


class FixtureStore(S3Store):
    def __str__(self):
        # Blood checks this exact URI when connecting to the private relay.
        return f"s3://{self.bucket}/{self.prefix}"


def fixture(root, binary):
    objects = root / "objects"
    repo = Repo(objects, workers=1)
    rng = random.Random(42)
    original = rng.randbytes(SIZE)
    replacement = rng.randbytes(SIZE)

    def file(data, prefix=b""):
        packer = Packer({}, repo.io.put)
        if prefix:
            packer.add(prefix)
        loc = packer.add(data)
        packer.flush()
        return dict(kind="file", mode=0o644, mtime=1, size=len(data), chunks=[loc])

    directory = dict(kind="dir", mode=0o755, mtime=1)
    clip = file(original)
    rows = {"": directory, MOVIE: clip}
    base = repo._finish("main", None, None, rows, "baseline").id
    cases = {}

    def publish(name, entries, path=MOVIE, data=original):
        repo.fork(base, name)
        pin = repo.publish(name, base, entries, {}).id
        cases[name] = (pin, path, data)

    publish("unrelated", dict(rows, other=directory))
    publish("rename", {"": directory, "renamed.mov": clip}, "renamed.mov")
    publish("copy", {**rows, "copy.mov": clip}, "copy.mov")
    # Same bytes, different pack and physical offset, to distinguish content reuse.
    publish("repacked_copy", {**rows, "copy.mov": file(original, b"padding")}, "copy.mov")
    publish("replace", {"": directory, MOVIE: file(replacement)}, data=replacement)
    for name, offset in (("edit_outside", INSIDE + 2 * FRAME), ("edit_inside", INSIDE)):
        repo.fork(base, name)
        changed = rng.randbytes(EDIT)
        manifest(root, SIZE, offset, changed)
        result = subprocess.run(
            [binary, "--store", objects, "patch", "--base", base, "-b", name,
             "-m", "edit", "--", MOVIE, root / "manifest"],
            env={}, stdin=subprocess.DEVNULL, capture_output=True, check=True, timeout=30,
        )
        pin = astra.commit(json.loads(result.stdout)["commit"])
        cases[name] = (pin, MOVIE, original[:offset] + changed + original[offset + EDIT:])

    for name, (pin, path, data) in cases.items():
        view = repo.snapshot(name)
        require(view.id == pin and view.commit["parents"] == [base], f"{name}: wrong lineage")
        require(view.read(path) == data, f"{name}: bad fixture bytes")
    return MemorySDK(objects), (base, MOVIE, original), cases


def read(api, sdk, target, offset, length):
    pin, path, data = target
    output = io.BytesIO()
    with sdk.lock:
        gets, size = sdk.gets, sdk.size
    api.read(pin, path, output, len(data), offset, length)
    with sdk.lock:
        counts = dict(pack_gets=sdk.gets - gets, pack_bytes=sdk.size - size)
    expected = data[offset:offset + length]
    require(len(expected) == length and output.getvalue() == expected,
            f"wrong bytes for {path} at {pin}")
    return counts


def measure(binary, length=FRAME):
    require(length in (FRAME, EDIT), "use a full frame or the 4 KiB edit window")
    offset = START if length == FRAME else INSIDE
    results = {}
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        sdk, base, cases = fixture(root, binary)
        store = FixtureStore(BUCKET, PREFIX, client=sdk)
        with contextlib.redirect_stdout(io.StringIO()):
            status = astra_auth.main(["init", "--auth-file", str(root / "auth.json"),
                                      "--output-dir", str(root / "tokens")])
            require(status == 0, "synthetic auth setup failed")
        for name, child in cases.items():
            with gateway(root, store, binary) as agent, contextlib.closing(
                astra.Gateway(agent.origin, root / "tokens/viewer.token")
            ) as viewer:
                viewer.read_attempts = 1
                steps = [("original", agent, base), ("shared", viewer, base),
                         ("child", viewer, child), ("child_shared", agent, child),
                         ("original_again", agent, base)]
                results[name] = {step: read(api, sdk, target, offset, length)
                                 for step, api, target in steps}
                meter = agent.json("meter")
                require(meter["ranges"] == len(steps)
                        and meter["file_bytes"] == len(steps) * length,
                        f"{name}: HTTP range meter mismatch")
    return dict(file_bytes=SIZE, frame_bytes=FRAME, edit_bytes=EDIT,
                read_offset=offset, read_bytes=length, cases=results)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bin", type=Path, default=os.getenv("DRIFT_BIN", "./drift"))
    parser.add_argument("--read-bytes", type=int, choices=(EDIT, FRAME), default=FRAME)
    args = parser.parse_args()
    print(json.dumps(measure(args.bin.resolve(strict=True), args.read_bytes), indent=2))


if __name__ == "__main__":
    main()
