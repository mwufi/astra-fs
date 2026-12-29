"""Compare full and pinned replay in fresh CLI processes with warm OS caches."""

import argparse
import hashlib
import json
import math
import os
import platform
import random
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

MIB = 1 << 20


def require(ok, detail):
    if not ok:
        raise ValueError(detail)


def batch(source, packs, seed, pack_size=MIB):
    rng = random.Random(seed)
    keys = []
    for kind, size in [("packs", pack_size)] * packs + [("pages", 32768), ("commits", 512)]:
        data = rng.randbytes(size)
        digest = hashlib.sha256(data).hexdigest()
        key = f"{kind}/{digest[:2]}/{digest}"
        (source / key).parent.mkdir(parents=True, exist_ok=True)
        (source / key).write_bytes(data)
        keys.append(key)
    return keys


def distribution(ns):
    ordered = sorted(ns)
    return dict(p50=ordered[len(ns) // 2], p95=ordered[math.ceil(.95 * len(ns)) - 1],
                max=ordered[-1], samples=ns)


def trial(binary, original, root, mib, pairs, batches, trace):
    full, sealed, source = root / "full", root / "sealed", root / "source"
    full.mkdir(mode=0o700)
    commands = {full: [original], sealed: [binary]}

    def cli(store, op, *args):
        cmd = [*commands[store], op, store, *args]
        start = time.perf_counter_ns()
        raw = subprocess.check_output(cmd, env={})
        elapsed = time.perf_counter_ns() - start
        return (raw if op == "get" else json.loads(raw)), elapsed

    def append(store, old, keys):
        new, ns = cli(store, "append", old["receipt"], old["head"] or "-", source, *keys)
        require(new["head"] == keys[-1].split("/")[-1] and not new["torn_bytes"], new)
        require(new["objects"] == old["objects"] + len(keys), new)
        require(new["valid_bytes"] > old["valid_bytes"] and new["receipt"] != old["receipt"], new)
        return new, ns

    # Vary payload size independently of the number of receipt proofs.
    prefix, _ = cli(full, "init")
    history = []
    for i in range(batches):
        keys = batch(source, max(1, mib // batches), i + 1, min(MIB, mib * MIB // batches))
        prefix, _ = append(full, prefix, keys)
        if not i:
            history = [keys[0], *keys[-2:]]
    history.append(keys[-1])
    tail = batch(source, 1, 0)
    size = prefix["valid_bytes"]
    require((full / "main.wal").stat().st_size == size, prefix)
    shutil.copytree(full, sealed)
    for parent in (root, root.parent):
        fd = os.open(parent, os.O_DIRECTORY | os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    for store in commands:
        require(cli(store, "inspect", prefix["receipt"])[0] == prefix, "bad clone")
    seal, seal_ns = cli(sealed, "seal", prefix["receipt"])
    commands[sealed] += ["--pin", seal["pin"]]
    require(cli(sealed, "inspect", prefix["receipt"])[0] == prefix, "seal changed history")
    overhead = (sealed / "active/tail.wal").stat().st_size
    final, full_append = append(full, prefix, tail)
    pinned, sealed_append = append(sealed, prefix, tail)
    require(final == pinned, "different append receipts")
    growth = final["valid_bytes"] - size
    require((full / "main.wal").stat().st_size == size + growth, final)
    require((sealed / "main.wal").stat().st_size == size, "sealed prefix changed")
    require((sealed / "active/tail.wal").stat().st_size == overhead + growth, "wrong tail growth")

    samples = {full: [], sealed: []}
    for i in range(pairs):
        for store in ((sealed, full) if i % 2 else (full, sealed)):
            state, ns = cli(store, "inspect", final["receipt"])
            require(state == final, state)
            samples[store].append(ns)
    reads = {}
    if trace:
        # Keep tracing out of the latency samples. These inputs have no
        # repeated keys, so replay need not reread a duplicate object.
        for store in (full, sealed):
            path = root / "reads"
            output = subprocess.check_output(
                ["strace", "-yy", "-e", "trace=fsync,pread64", "-o", path,
                 *commands[store], "inspect", store, final["receipt"]], env={}
            )
            lines = path.read_text().splitlines()
            require(json.loads(output) == final and sum(s.startswith("fsync(") for s in lines) == 2,
                    "wrong traced replay")
            reads[store.name] = sum(int(s.rsplit("=", 1)[1]) for s in lines
                                    if s.startswith("pread64(") and ".wal>" in s)
        require(reads == {"full": size + growth, "sealed": overhead + growth + 16 + 4096 + 32}, reads)
    for key in (*history, *tail):
        expected = (source / key).read_bytes()
        for store in commands:
            require(cli(store, "get", key)[0] == expected, key)
    return dict(prefix_batches=batches, prefix_bytes=size, prefix_objects=prefix["objects"], seal_bytes=overhead,
                tail_growth_bytes=growth, final=final, seal_ns=seal_ns, pread_bytes=reads,
                reopen_append_ns=dict(full=full_append, sealed=sealed_append),
                full_inspect_ns=distribution(samples[full]),
                sealed_inspect_ns=distribution(samples[sealed]))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary", type=Path)
    parser.add_argument("--baseline", type=Path, help="pre-checkpoint lab executable")
    parser.add_argument("--trace", action="store_true", help="measure replay bytes with Linux strace")
    parser.add_argument("--pairs", type=int, choices=(15, 21), default=21)
    args = parser.parse_args()
    runs = []
    binary = args.binary.resolve(strict=True)
    original = (args.baseline or binary).resolve(strict=True)
    for mib, batches in ((4, 2), (32, 2), (128, 2), (4, 256)):
        with tempfile.TemporaryDirectory(prefix="restart-", dir=os.environ["TMPDIR"]) as name:
            runs.append(trial(binary, original, Path(name), mib, args.pairs, batches, args.trace))
    print(json.dumps(dict(system=f"{platform.system()} {platform.machine()}",
                          pairs=args.pairs, separate_baseline=binary != original,
                          full_first_on_even_pairs=True, trials=runs), indent=2))
