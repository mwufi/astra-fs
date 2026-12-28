"""Measure cold path selection and frame alignment on generated local data.

Run with the Linux drift executable. The bridge probes invoke the same Snapshot
class as a mount, without the kernel or readahead. Each probe starts a fresh reader.
"""

import argparse
import hashlib
import json
import os
import platform
import random
import subprocess
import sys
import tempfile
from pathlib import Path

FRAME = 128 * 1024
BLOCK = 4096


def require(ok, message):
    if not ok:
        raise RuntimeError(message)


def bridge(binary, store, revision, requests):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from bridges.mount import Engine, Snapshot

    view = Snapshot(Engine(binary, store), revision, stats=True)
    try:
        for path, offset, length in json.loads(requests):
            sys.stdout.buffer.write(view.read(path, offset, length))
    finally:
        view.close()


def probe(binary, root, count):
    store = root / "store"
    env = {k: v for k, v in os.environ.items() if not k.startswith("DRIFT_")}

    def run(*args):
        proc = subprocess.run(args, capture_output=True, timeout=120, check=True, env=env)
        return proc.stdout, json.loads(proc.stderr.splitlines()[-1])

    def cli(*args):
        return run(binary, "--store", store, "--stats", *args)

    def reader(pin, ranges):
        return run(
            sys.executable, "-I", "-B", __file__, "_bridge", binary, store, pin, json.dumps(ranges)
        )

    def publish(src, branch):
        commit = cli("push", src, "-b", branch)[0].decode().strip()
        cli("verify", commit)
        return commit

    def with_payload(stats, metadata):
        return dict(stats, payload_bytes=stats["get_bytes"] - metadata["get_bytes"])

    def checkout(pin, paths, title):
        dest = root / title
        flags = [flag for name in paths for flag in ("--only", name)]
        value, stats = cli("checkout", pin, dest, *flags)
        require(value.decode().strip() == pin, "wrong checkout")
        require({p.name: p.read_bytes() for p in dest.iterdir()} == paths, "bad partial checkout")
        return stats

    a, b = b"A" * BLOCK, b"B" * BLOCK
    src = root / "neighbors"
    src.mkdir()
    files = {"a": a, "b": b}
    for name, value in files.items():
        (src / name).write_bytes(value)
    (src / "unused").write_bytes(random.Random(42).randbytes(3 << 20))
    base = publish(src, "neighbors")
    encoded, metadata = cli("index", base)
    index = json.loads(encoded)
    first, second = (index[k]["chunks"][0] for k in files)
    pack_bytes = first[4]
    require(first[2] == second[2] and first[3] + BLOCK == second[3], "expected adjacent chunks")
    require(pack_bytes == (3 << 20) + 2 * BLOCK, "expected one shared pack")
    one = checkout(base, {"a": a}, "selected-one")
    two = checkout(base, files, "selected-two")
    data, dynamic = reader(base, [["a", 0, BLOCK], ["b", 0, BLOCK]])
    require(data == a + b, "reader returned wrong neighbors")
    _, prefetch = cli("prefetch", base, "--only", "a", "--cache", root / "cache")
    neighbors = dict(
        pack_bytes=pack_bytes,
        metadata=metadata,
        checkout_one=with_payload(one, metadata),
        checkout_two=with_payload(two, metadata),
        bridge_two=with_payload(dynamic, metadata),
        prefetch_one=with_payload(prefetch, metadata),
    )

    src = root / "asset"
    src.mkdir()
    data = random.Random(37).randbytes(16 << 20)
    (src / "asset.bin").write_bytes(data)
    pin = publish(src, "asset")
    entry, metadata = cli("stat", pin, "asset.bin")
    require(cli("index", pin)[1] == metadata, "need one metadata page")
    start = 0
    for _, size, _, _, _, frames in json.loads(entry)["asset.bin"]["chunks"]:
        offset = (start // FRAME + 2) * FRAME
        within = (offset - start) % FRAME
        if size > 5 * FRAME and frames and 0 < within <= FRAME - BLOCK:
            break
        start += size
    else:
        raise RuntimeError("expected a large unaligned chunk")
    exact, direct = cli("cat", pin, "asset.bin", "--offset", str(offset), "--length", str(BLOCK))
    from_bridge, buffered = reader(pin, [["asset.bin", offset, BLOCK]])
    require(exact == from_bridge == data[offset : offset + BLOCK], "wrong asset range")
    aligned = dict(
        file_bytes=len(data),
        chunk_start=start,
        chunk_bytes=size,
        probe_offset=offset,
        offset_within_frame=within,
        metadata=metadata,
        direct=with_payload(direct, metadata),
        bridge=with_payload(buffered, metadata),
    )

    scale = []
    src = root / "many"
    src.mkdir()
    (src / "a").write_bytes(a)
    previous = 0
    for n in (64, count):
        for i in range(previous, n):
            (src / f"unused-{i:05}").touch()
        previous = n
        pin = publish(src, f"files-{n}")
        _, stat = cli("stat", pin, "a")
        _, metadata = cli("index", pin)
        body, cat = cli("cat", pin, "a")
        require(body == a, "wrong selected data")
        partial = checkout(pin, {"a": a}, f"out-{n}")
        scale.append(
            dict(other_files=n, stat=stat, all_metadata=metadata, cat=cat, checkout_one=partial)
        )
    return dict(
        arch=platform.machine(),
        kernel=platform.release(),
        binary_sha256=hashlib.sha256(binary.read_bytes()).hexdigest(),
        stats="Logical reads on a directory store by immutable ID, no prior cache. "
        "Payload subtracts metadata for the same commit. Bridge probes exclude kernel readahead.",
        selected_file_bytes=BLOCK,
        frame_bytes=FRAME,
        neighbors=neighbors,
        unaligned_chunk=aligned,
        path_scaling=scale,
    )


if __name__ == "__main__":
    if sys.argv[1:2] == ["_bridge"]:
        bridge(*sys.argv[2:])
    else:
        parser = argparse.ArgumentParser(description=__doc__)
        parser.add_argument("binary", type=Path)
        parser.add_argument("--others", type=int, default=32768)
        args = parser.parse_args()
        if not 128 <= args.others <= 100000:
            parser.error("choose 128..100000 unrelated files")
        with tempfile.TemporaryDirectory() as tmp:
            print(
                json.dumps(
                    probe(args.binary.resolve(strict=True), Path(tmp), args.others), indent=2
                )
            )
