"""Measure logical v1 object traffic on disposable, generated data.

Run python3 -IB tests/patch_probe.py [--root PATH | --bin ./drift].
Use --root for a trusted reference tree or --bin for native writes and reads.
Read probes start cold after metadata load and repeat the first request last.
"""

import argparse
import contextlib
import json
import random
import subprocess
import sys
import tempfile
import zlib
from pathlib import Path
from types import SimpleNamespace


def seed(store, files):
    repo = Repo(store)
    packer = Packer({}, repo.io.put)
    rows = {"": dict(kind="dir", mode=0o755, mtime=0)}
    for name, data in files.items():
        # Force a single locator even for the maximum-size random input.
        rows[name] = dict(
            kind="file", mode=0o644, mtime=0, size=len(data), chunks=[packer.add(data)]
        )
    packer.flush()
    return repo._finish("main", None, None, rows, "Seed").id


def probe_reads(store, pin, requests):
    if args.bin:
        cache = store.parent / (pin + "-cache")
        cmd = [args.bin, "--store", store, "--cache", cache, "--stats"]
        subprocess.run([*cmd, "prefetch", "--metadata", pin], capture_output=True, check=True)
        sizes = []
        for name, offset, expected in requests:
            # If local cache installation is unavailable, stat shows the
            # descriptor and page bytes that each fresh cat will reread.
            meta = subprocess.run([*cmd, "stat", pin, name], capture_output=True, check=True)
            result = subprocess.run(
                [*cmd, "cat", pin, name, "--offset", str(offset), "--length", str(len(expected))],
                capture_output=True, check=True,
            )
            assert result.stdout == expected
            sizes.append(json.loads(result.stderr)["get_bytes"] - json.loads(meta.stderr)["get_bytes"])
        return sizes
    repo = Repo(store, workers=1)
    view = repo.snapshot(pin)
    _ = view.entries
    sizes = []
    for name, offset, expected in requests:
        before = repo.io.counts["get_bytes"]
        assert view.read(name, offset, len(expected)) == expected
        sizes.append(repo.io.counts["get_bytes"] - before)
    return sizes


def edit(store, branch, base, original, parts, destination):
    repo = Repo(store)
    rows = repo.snapshot(base).entries.copy()
    size = len(original)
    spec = Patch(branch, base, "render", size, "Edit", size, parts)
    if args.bin:
        actor = SimpleNamespace(can_write=lambda branch, path: True)
        with contextlib.closing(Origin(store, args.bin)) as origin:
            pin, cost = origin.patch(spec, actor, size)
        tip = repo.snapshot(pin)
        changed = tip.entry("render")
        # Each generated case replaces a single page, descriptor and branch ref.
        cost["metadata_put_bytes"] = (
            sum(len(repo.origin("pages", h)) for h in tip.ids)
            + len(repo.origin("commits", pin)) + 64
        )
    else:
        before = repo.io.counts.copy()
        changed, cost = spec.rewrite(repo, rows["render"])
        delta = repo.io.counts - before
        assert cost == dict(
            patch_read_bytes=delta["get_bytes"],
            patch_write_bytes=delta["put_bytes"],
            patch_pack_gets=delta["packs_gets"],
            patch_pack_puts=delta["packs_puts"],
        )
        # Normalize the page's only variable field for reproducible compression.
        rows["render"] = dict(changed, mtime=1_700_000_000_000_000_000)
        before = repo.io.counts["put_bytes"]
        tip = repo.publish(branch, base, rows, {}, "Edit")
        cost["metadata_put_bytes"] = repo.io.counts["put_bytes"] - before
    pages = [repo.origin("pages", h) for h in tip.ids]
    cost.update(
        patch_bytes=sum(len(data) for _, data in parts),
        result_locators=len(changed["chunks"]),
        compressed_page_bytes=sum(map(len, pages)),
        level_one_page_bytes=sum(len(zlib.compress(zlib.decompress(page), 1)) for page in pages),
        decoded_page_bytes=sum(len(zlib.decompress(page)) for page in pages),
    )
    expected = bytearray(original)
    for start, data in parts:
        expected[start : start + len(data)] = data
    cold = Repo(store).snapshot(tip.id)
    cold.verify()
    cold.checkout(destination)
    assert (destination / "render").read_bytes() == expected
    if "clone" in rows:
        assert (destination / "clone").read_bytes() == original
        positions = (7, FRAME + 7, 2 * FRAME + 7, 7)
        cost["pack_bytes_per_one_byte_read"] = probe_reads(
            store, tip.id, [("render", i, expected[i : i + 1]) for i in positions]
        )
    assert Repo(store).snapshot(base).read("render") == original
    cost["cold_restore_and_pin_verified"] = True
    return tip.id, expected, cost


def run(root):
    size = 16 << 20
    result = {"source_chunk_bytes": size, "frame_bytes": FRAME}
    source = random.Random(137).randbytes(size)
    store = root / "random"
    base = seed(store, {"clone": source, "render": source})
    for case, pos in (("inside", 96 * FRAME + 333), ("crossing", 96 * FRAME - 5)):
        Repo(store).fork(base, case)
        _, _, result[case] = edit(store, case, base, source, ((pos, b"abcdefghij"),), root / case)

    store = root / "recovery"
    source = b"B" * size
    base = seed(store, {"render": source})
    pin, previous, result["tail"] = edit(
        store, "main", base, source, ((size - 128, b"From-Linux"),), root / "tail"
    )
    parts = tuple((i * FRAME + 11, b"Z") for i in range(40))
    _, _, result["forty"] = edit(store, "main", pin, previous, parts, root / "forty")

    store = root / "small"
    rng = random.Random(17)
    files = {f"{i:04}.blob": rng.randbytes(4096) for i in range(1024)}
    pin = seed(store, files)
    rows = Repo(store).snapshot(pin).entries
    assert len({rows[name]["chunks"][0][2] for name in files}) == 1
    names = [f"{i:04}.blob" for i in (0, 700, 123, 72, 0)]
    result["pack_bytes_per_4k_read"] = probe_reads(store, pin, [(k, 0, files[k]) for k in names])
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--bin", type=Path)
    source.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    args = parser.parse_args()
    if not __debug__:
        parser.error("run with assertions enabled")
    sys.path.insert(0, str(args.root.resolve(strict=True)))
    if args.bin:
        args.bin = args.bin.resolve(strict=True)
    from bridges.cloud.origin import Origin, Patch
    from reference.driftfs.layout import FRAME, Packer
    from reference.driftfs.repo import Repo

    with tempfile.TemporaryDirectory(prefix="astra-patch-") as work:
        print(json.dumps(run(Path(work)), indent=2))
