"""Compare cold page scans through the native reader on two content-defined media files.

Run python3 -IB tests/bench_scan_layout.py --bin ./drift [--mib 16] [--seed 1].
The two clips share --mib equally. A separate 4 MiB aligned control uses the
same native push. Counts are logical store operations, without a mount or network.
"""

import argparse
import contextlib
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from bridges.mount import Engine, Snapshot
from reference.driftfs.layout import FRAME

MIB = 1 << 20
CLIPS = ("a.media", "b.media")
CONTROL = "aligned.media"


def measure(engine, pin, files, requests, stream):
    # One fresh process, predictor and verified-frame cache for every trace.
    engine.stream_reads = stream
    with tempfile.TemporaryFile() as log:
        engine.reader_stderr = log
        with contextlib.closing(Snapshot(engine, pin, stats=True)) as view:
            for name, pos in requests:
                expected = files[name][pos:pos + FRAME]
                if len(expected) != FRAME or view.read(name, pos, FRAME) != expected:
                    raise AssertionError(f"incorrect page at {name} + {pos}")
        log.seek(0)
        stats = json.loads(log.read())
    if stats["cache_hits"] or stats["puts"]:
        raise AssertionError("expected a cold read-only native process")
    return {key: stats[key] for key in ("gets", "get_bytes")}


def traces(size, cut):
    a, b = CLIPS
    first = [(a, pos) for pos in range(0, size, FRAME)]
    second = [(b, pos) for pos in range(0, size, FRAME)]
    yield "one_page", first[:1]
    yield "two_pages", first[:2]
    yield "one_page_across_cut", [(a, cut - cut % FRAME)]
    yield "last_two_pages_b", second[-2:]
    yield "stop_after_three", first[:3]
    # The third demand starts exactly at a MiB, leaving a whole window to fill.
    boundary = MIB // FRAME
    yield "stop_after_three_at_mib", first[boundary - 2:boundary + 1]
    yield "aligned_four_mib", [(CONTROL, pos) for pos in range(0, 4 * MIB, FRAME)]
    yield "first_four_mib", first[:4 * boundary]
    yield "scan_a", first
    yield "scan_b", second
    yield "interleaved", [page for pair in zip(first, second) for page in pair]


def experiment(binary, root, mib, seed):
    source = root / "source"
    source.mkdir()
    size = mib * MIB // 2
    # The repeating pattern yields one native 4 MiB chunk with distinct frames.
    files = {CONTROL: b"".join(bytes([i]) * FRAME for i in range(4 * MIB // FRAME))}
    for number, name in enumerate(CLIPS, seed):
        files[name] = hashlib.shake_256(f"astra-media-{number}".encode()).digest(size)
    for name, data in files.items():
        (source / name).write_bytes(data)
    for path in [*source.iterdir(), source]:
        os.utime(path, (1_700_000_000, 1_700_000_000))
    engine = Engine(binary, root / "store")
    pin = engine.run("push", source).decode().strip()
    index = json.loads(engine.run("index", pin))
    layout = {}
    for name, data in files.items():
        chunks = index[name]["chunks"]
        sizes = [c[1] for c in chunks]
        if sum(sizes) != len(data):
            raise AssertionError("invalid native chunk sizes")
        layout[name] = dict(chunk_bytes=sizes, packs=len({c[2] for c in chunks}))
    if layout[CONTROL]["chunk_bytes"] != [4 * MIB]:
        raise AssertionError("control is no longer one aligned 4 MiB chunk")
    cuts = []
    pos = 0
    for length in layout[CLIPS[0]]["chunk_bytes"][:-1]:
        pos += length
        if pos % FRAME:
            cuts.append(pos)
    if not cuts:
        raise ValueError("no unaligned cut in a.media, try a different seed or larger fixture")

    # --stats includes the descriptor and index. Subtract an otherwise identical
    # pinned serve with no requests. Python _fetch counts can differ from GETs.
    metadata = measure(engine, pin, files, [], False)
    results = {}
    for scenario, requests in traces(size, cuts[0]):
        row = dict(pages=len(requests), requested_bytes=len(requests) * FRAME)
        for mode, stream in (("demand", False), ("read_ahead", True)):
            stats = measure(engine, pin, files, requests, stream)
            row[mode] = dict(pack_gets=stats["gets"] - metadata["gets"],
                             pack_bytes=stats["get_bytes"] - metadata["get_bytes"])
        if len(requests) <= 2 and row["demand"] != row["read_ahead"]:
            raise AssertionError(f"speculation on a short trace: {scenario}")
        results[scenario] = row
    return dict(drift=engine.run("--version").decode().strip(), seed=seed, bytes_per_clip=size,
                page_bytes=FRAME, first_unaligned_cut=cuts[0], layout=layout,
                open_metadata=metadata, traces=results)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bin", type=Path, default=Path(os.getenv("DRIFT_BIN", ROOT / "drift")))
    parser.add_argument("--mib", type=int, default=16, help="combined clip size in MiB (8–28), plus 4 MiB control")
    parser.add_argument("--seed", type=int, default=1, help="first clip seed, second uses seed + 1")
    args = parser.parse_args()
    if not 8 <= args.mib <= 28:
        parser.error("expected 8–28 MiB of clips plus a 4 MiB control")
    binary = args.bin.resolve(strict=True)
    with tempfile.TemporaryDirectory() as tmp:
        env = dict(PATH=os.defpath, HOME=tmp, TMPDIR=tmp)
        with patch.dict(os.environ, env, clear=True):
            report = experiment(binary, Path(tmp).resolve(), args.mib, args.seed)
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
