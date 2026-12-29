"""Measure APACK01 cold, one-behind and current readers on loopback Moto.

Run with python3 -IB tests/bench_replay.py ./astra-layer ./astra-pack.
One synthetic 64 MiB base, one 4 KiB edit per pack. A fresh replay starts
with the base already present. The separate full transfer stages a checked
file and never installs it. CPU includes Python, Moto and native children.
--compare-current focuses on repeated checks of a single current reader.
It times the full hash, first cache fill and validated hit on the same WAL.
"""

import argparse
from collections import defaultdict
from hashlib import sha256
import json
import os
from pathlib import Path
import random
import resource
import shutil
import subprocess
from statistics import median
import sys
import tempfile
from time import perf_counter_ns, process_time_ns
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]
from bench_history import cache_generation
from gateway_s3 import BUCKET, PREFIX, emulator, require
from labs.layer_sync import publish, safe_replay
from scripts.layer_client import Layer
from scripts.layer_roundtrip import MIB, _fingerprint, _tool, _validate, _verify, _write

SIZE, BLOCK, TRIALS = 64 * MIB, 4096, 3
HEADS = (1, 32, 128)
CURRENT_TRIALS = 7


def child_cpu():
    usage = resource.getrusage(resource.RUSAGE_CHILDREN)
    return (usage.ru_utime + usage.ru_stime) * 1000


def download(peer, s3, tmp, head, digest):
    # One common head GET. The expected full-image hash is trusted fixture data.
    require(peer.load() == head, "head changed")
    obj = s3.get_object(Bucket=BUCKET, Key=f"{PREFIX}/images/{digest.hex()}")
    actual = sha256()
    with obj["Body"] as stream, tempfile.TemporaryFile(dir=tmp) as out:
        while chunk := stream.read(MIB):
            actual.update(chunk)
            out.write(chunk)
        require(out.tell() == SIZE and actual.digest() == digest, "wrong image")
        out.flush()
        os.fsync(out.fileno())


def run(tmp, layer, exporter, meter, s3, compare_current=False):
    rng = random.Random(712)
    model = bytearray(rng.randbytes(SIZE))
    source, cache = tmp / "source", tmp / "cache"
    (source / "base").mkdir(parents=True)
    (source / "base/1").write_bytes(model)
    cache.mkdir(mode=0o700)
    base, sizes = _fingerprint(exporter, source), {1: SIZE}
    writer = publish.Mirror(s3, BUCKET, PREFIX, base=base, sizes=sizes)
    head = writer.load()
    samples = defaultdict(list)

    def measure(seq, mode, fn, *args, **kwargs):
        meter.take()
        native, cpu, start = child_cpu(), process_time_ns(), perf_counter_ns()
        result = fn(*args, **kwargs)
        wall = (perf_counter_ns() - start) / 1e6
        process = (process_time_ns() - cpu) / 1e6
        native = child_cpu() - native
        calls = meter.take()
        expected = {"cold": seq, "catchup": 1, "current": 0, "image": 1, "fill": 0, "hit": 0}[mode]
        size = SIZE if mode == "image" else BLOCK + 104
        require(len(calls) == 1 + expected and calls[0].key == "refs/layer"
                and all(c.method == "GET" and c.status == 200 for c in calls)
                and [c.size for c in calls] == [32] + [size] * expected, "wrong requests")
        samples[seq, mode].append(dict(gets=len(calls), body_bytes=sum(c.size for c in calls),
                                       wall_ms=wall, cpu_ms=process + native, native_ms=native))
        return result

    def receive(root, previous=None, fingerprint_cache=None):
        peer = publish.Mirror(s3, BUCKET, PREFIX)
        return safe_replay.receive(peer, layer, exporter, root, base, sizes, previous,
                                   expected=head[0], fingerprint_cache=fingerprint_cache)

    def compare(root, receipt):
        wal = root / "layer.wal"
        state = wal.read_bytes()
        check_output = subprocess.check_output

        def check(mode, directory=None):
            timings = {}

            def timed(command, **kwargs):
                require(command[-2] == "fingerprint" and not timings, "unexpected invocation")
                start, cpu = perf_counter_ns(), child_cpu()
                result = check_output(command, **kwargs)
                timings.update(fingerprint_ms=(perf_counter_ns() - start) / 1e6,
                               fingerprint_cpu_ms=child_cpu() - cpu)
                return result

            with patch.object(subprocess, "check_output", timed):
                got = measure(receipt.sequence, mode, receive, root, receipt, directory)
            require(timings and got == receipt and wal.read_bytes() == state, "changed receipt")
            samples[receipt.sequence, mode][-1].update(timings)

        for i in range(CURRENT_TRIALS):
            with tempfile.TemporaryDirectory(dir=tmp) as directory:
                check("fill", directory)
                record = Path(directory) / "apack-base-v1"
                generation = cache_generation(record, base)
                for mode in (("current", "hit") if i % 2 else ("hit", "current")):
                    check(mode, directory if mode == "hit" else None)
                require(cache_generation(record, base) == generation, "unexpected refill")

    roots = [tmp / f"reader-{i}" for i in range(1 if compare_current else TRIALS)]
    for root in roots:
        shutil.copytree(source / "base", root / "base")
    receipts = [receive(root) for root in roots]
    log = source / "layer.wal"
    with Layer(layer, source) as sender:
        require(sender.size(1) == SIZE, "invalid base")
        cursor = log.stat().st_size
        require(cursor == 40, "expected ALOG/02")
        for seq, block in enumerate(rng.sample(range(SIZE // BLOCK), max(HEADS)), 1):
            offset, data = block * BLOCK, rng.randbytes(BLOCK)
            edits = [(1, offset, data)]
            _write(sender, edits)
            end = log.stat().st_size
            raw = _tool(exporter, "--cache", cache, source, str(cursor), str(end),
                        head[0].hex(), str(seq))
            digest = _validate(raw, base, sizes, head[0], seq, edits)
            head = writer.publish(raw, head)
            require(head[0] == digest, "wrong publication")
            cursor = end
            model[offset:offset + BLOCK] = data
            if compare_current:
                if seq in HEADS:
                    receipts[0] = receive(roots[0], receipts[0])
                    compare(roots[0], receipts[0])
                    _verify(layer, roots[0], {1: model})
                continue
            if seq + 1 in HEADS:
                receipts = [receive(root, old) for root, old in zip(roots, receipts)]
            if seq not in HEADS:
                continue
            for i, root in enumerate(roots):
                previous = receipts[i]
                require(previous.sequence == seq - 1, "wrong checkpoint")
                wal = root / "layer.wal"
                before = wal.stat().st_size
                saved = measure(seq, "catchup", receive, root, previous)
                require(saved.records == saved.sequence == seq and saved.digest == digest
                        and wal.stat().st_size == before + BLOCK + 144, "wrong suffix")
                receipts[i] = saved
                state = wal.read_bytes()
                require(measure(seq, "current", receive, root, saved) == saved
                        and wal.read_bytes() == state, "current receipt changed")
                _verify(layer, root, {1: model})
                with tempfile.TemporaryDirectory(dir=tmp) as directory:
                    cold = Path(directory)
                    shutil.copytree(source / "base", cold / "base")
                    fresh = measure(seq, "cold", receive, cold)
                    require(fresh[:3] == saved[:3] and fresh.records == seq
                            and (cold / "layer.wal").stat().st_size == 136 + seq * (BLOCK + 48),
                            "wrong full replay")
                    _verify(layer, cold, {1: model})

    if not compare_current:
        digest = sha256(model).digest()
        s3.put_object(Bucket=BUCKET, Key=f"{PREFIX}/images/{digest.hex()}",
                      Body=bytes(model), IfNoneMatch="*")
        for _ in range(TRIALS):
            measure(max(HEADS), "image", download, publish.Mirror(s3, BUCKET, PREFIX),
                    s3, tmp, head, digest)
    return [dict(sequence=n, mode=mode, **{
        k: round(median(row[k] for row in rows), 3) for k in rows[0]
    }) for (n, mode), rows in samples.items()]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("layer", type=Path)
    parser.add_argument("pack", type=Path)
    parser.add_argument("--compare-current", action="store_true")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, clear=True):
        os.environ.update(HOME=tmp, TMPDIR=tmp, NO_PROXY="127.0.0.1", AWS_MAX_ATTEMPTS="1",
                          AWS_ACCESS_KEY_ID="testing", AWS_SECRET_ACCESS_KEY="testing",
                          AWS_DEFAULT_REGION="us-east-1", AWS_EC2_METADATA_DISABLED="true",
                          AWS_CONFIG_FILE=os.devnull, AWS_SHARED_CREDENTIALS_FILE=os.devnull)
        with emulator() as (meter, s3, versions):
            rows = run(Path(tmp).resolve(), args.layer.resolve(), args.pack.resolve(),
                       meter, s3, args.compare_current)
    trials = CURRENT_TRIALS if args.compare_current else TRIALS
    print(json.dumps(dict(**versions, trials=trials, base=SIZE, block=BLOCK, medians=rows), indent=2))


if __name__ == "__main__":
    main()
