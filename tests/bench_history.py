"""Compare native APACK01 publication with optional pins against loopback Moto.

Run with python3 -IB tests/bench_history.py ./astra-layer ./astra-pack.
Each trial uses a fresh ALOG/02 writer, prefix and Mirror. Timings include
WRIT, SYNC, exporter startup and fingerprint work, validation, publication
and any pin. Fixture creation, initial head lookup and checks are separate.
Object bytes exclude headers. Three trials rotate the order of the policies.
--compare-cache pairs each trial with an empty private fingerprint cache.
Its first export pays for a durable fill. All later exports must reuse it.
"""

import argparse
from collections import Counter, defaultdict, deque
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import json
import os
from pathlib import Path
import platform
import random
from statistics import median
import sys
import tempfile
from threading import Event
from time import perf_counter_ns
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]
from gateway_s3 import BUCKET, PREFIX, emulator, require
from labs.layer_sync import history, publish
from scripts.layer_client import Layer
from scripts.layer_roundtrip import MIB, _fingerprint, _receive, _tool, _validate, _write

POLICIES = ("off", "every", "end")


def traffic(calls, uploads):
    counts = Counter(GET=0, PUT=0, GET_bytes=0, PUT_bytes=0)
    for event in calls:
        method = event.method
        require(event.status == 200 and method in ("GET", "PUT"), str(event))
        counts[method] += 1
        counts[method + "_bytes"] += uploads.popleft() if method == "PUT" else event.size
    return counts


def cache_generation(record, base):
    data = record.read_bytes()
    require(len(data) == 104 and data[:8] == b"AFCAC01\n" and data[40:72] == base
            and data[72:] == sha256(data[:72]).digest(), "invalid fingerprint record")
    info = record.stat()
    return info.st_ino, info.st_ctime_ns


def trial(root, args, s3, meter, base, sizes, edits, policy, cached):
    prefix = f"{PREFIX}/{root.name}"
    mirror = publish.Mirror(s3, BUCKET, prefix, base=base, sizes=sizes)
    options = []
    if cached:
        cache = root.with_name(root.name + "-cache")
        cache.mkdir(mode=0o700)
        options = ["--cache", cache]
        generation = None
    head = mirror.load()
    require(head == publish.INITIAL, "reused publication prefix")
    meter.take()
    samples, work, packs = [], defaultdict(Counter), []
    uploads = deque()
    app = meter.app

    def observe(env, start):
        if env["REQUEST_METHOD"] == "PUT":
            uploads.append(int(env["CONTENT_LENGTH"]))
        return app(env, start)

    with Layer(args.layer, root) as writer, patch.object(meter, "app", observe):
        require(all(writer.size(i) == n for i, n in sizes.items()), "wrong base sizes")
        log = root / "layer.wal"
        cursor = log.stat().st_size
        require(cursor == 40 and log.read_bytes().startswith(b"ALOG/02\n"), "expected ALOG/02")
        for seq, edit in enumerate(edits, 1):
            pin = policy == "every" or (policy == "end" and seq == len(edits))
            start = perf_counter_ns()
            _write(writer, [edit])
            synced = perf_counter_ns()
            end = log.stat().st_size
            raw = _tool(args.pack, *options, root, str(cursor), str(end), head[0].hex(), str(seq))
            exported = perf_counter_ns()
            digest = _validate(raw, base, sizes, head[0], seq, [edit])
            checked = perf_counter_ns()
            head = mirror.publish(raw, head)
            published = perf_counter_ns()
            require(head[0] == digest, "different published digest")
            publication = meter.take()
            pin_time = 0
            if pin:
                before = perf_counter_ns()
                receipt = history.pin(mirror, f"sync-{seq}", base, sizes, expected=digest)
                pin_time = perf_counter_ns() - before
                require(receipt == digest, "pin changed revision")
            samples.append(dict(write_sync=synced - start, export=exported - synced,
                                validate=checked - exported, publish=published - checked,
                                through_publish=published - start, pin=pin_time,
                                total=published - start + pin_time))
            packs.append(raw)
            if cached:
                current = cache_generation(cache / "apack-base-v1", base)
                require(seq == 1 or current == generation, "unexpected fingerprint refill")
                generation = current
            hit = cached and seq > 1
            work["write_sync"].update(writes=1, syncs=1, payload_bytes=len(edit[2]),
                                      wal_append_bytes=end - cursor)
            work["export"].update(calls=1, wal_snapshot_bytes=end, output_bytes=len(raw),
                                  base_hash_bytes=0 if hit else sum(sizes.values()),
                                  fills=int(cached and seq == 1), hits=int(hit))
            work["validate"].update(calls=1, input_bytes=len(raw))
            cursor = end
            normal = traffic(publication, uploads)
            extra = traffic(meter.take(), uploads)
            require(not uploads, "unaccounted PUT")
            require(normal == dict(GET=1, PUT=2, GET_bytes=len(raw), PUT_bytes=len(raw) + 32),
                    f"unexpected publication traffic {normal}")
            expected = dict(GET=seq + 2, PUT=1, GET_bytes=sum(map(len, packs)) + 64, PUT_bytes=32)
            require(extra == (expected if pin else Counter()), f"unexpected pin traffic {extra}")
            work["publish"].update(normal, calls=1)
            work["pin"].update(extra, calls=int(pin))

    peer = publish.Mirror(s3, BUCKET, prefix)
    require(_receive(peer, head[0], publish.ZERO, 0, base, sizes) == (len(edits), edits),
            "incorrect final history")
    if policy != "off":
        seq = 1 if policy == "every" else len(edits)
        snapshot = history.resolve(peer, f"sync-{seq}", base, sizes)
        require(snapshot.sequence == seq and snapshot.edits == edits[:seq], "wrong saved edits")
    return packs, samples, dict(work)


def concurrent_pin(s3, meter, packs, base, sizes, edits):
    """Advance the head after the pin PUT reaches WSGI, before Moto accepts it."""
    prefix = f"{PREFIX}/race"
    publisher = publish.Mirror(s3, BUCKET, prefix, base=base, sizes=sizes)
    pinner, peer = (publish.Mirror(s3, BUCKET, prefix) for _ in range(2))
    first = publisher.publish(packs[0], publish.INITIAL)
    history.pin(pinner, "saved", base, sizes, expected=first[0])
    waiting, resume = Event(), Event()
    app = meter.app

    def pause(env, start):
        if env["REQUEST_METHOD"] == "PUT" and env["PATH_INFO"] == f"/{BUCKET}/{prefix}/pins/old":
            require(env.get("HTTP_IF_NONE_MATCH") == "*", "unconditional pin")
            waiting.set()
            require(resume.wait(10), "publication timeout")
        return app(env, start)

    with patch.object(meter, "app", pause), ThreadPoolExecutor(max_workers=1) as pool:
        job = pool.submit(history.pin, pinner, "old", base, sizes, expected=first[0])
        try:
            require(waiting.wait(10), "pin timeout")
            second = publisher.publish(packs[1], first)
        finally:
            resume.set()
        require(job.result(timeout=10) == first[0], "pin followed concurrent publication")
    try:
        history.pin(pinner, "old", base, sizes, expected=second[0])
    except publish.Conflict:
        pass
    else:
        raise AssertionError("overwrote existing pin")
    for name in ("saved", "old"):
        old = history.resolve(peer, name, base, sizes, expected=first[0])
        require(old.sequence == 1 and old.edits == edits[:1], "lost original pin")
    require(_receive(peer, second[0], publish.ZERO, 0, base, sizes) == (2, edits[:2]),
            "pin changed concurrent head")


def summary(trials, work):
    def median_ms(values):
        return round(median(values) / 1e6, 3)

    sums = [{key: sum(row[key] for row in samples) for key in samples[0]} for samples in trials]
    return dict(
        median_trial_ms={key: median_ms(t[key] for t in sums) for key in sums[0]},
        total_ms=[round(t["total"] / 1e6, 3) for t in sums],
        median_op_ms=median_ms(row["total"] for trial in trials for row in trial),
        pin_ms_by_seq=[median_ms(row["pin"] for row in seq) for seq in zip(*trials)],
        first_export_ms=median_ms(t[0]["export"] for t in trials),
        later_export_ms=median_ms(row["export"] for t in trials for row in t[1:]),
        work=work,
    )


def benchmark(tmp, args, meter, s3):
    sizes = {2: args.mib * MIB // 2, 10: args.mib * MIB // 2}
    rng = random.Random(712)
    seed = tmp / "base"
    seed.mkdir()
    for ident, size in sizes.items():
        with (seed / str(ident)).open("xb") as file:
            for _ in range(size // (MIB // 2)):
                file.write(rng.randbytes(MIB // 2))
    base = _fingerprint(args.pack, tmp)
    variants = ("full", "cached") if args.compare_cache else ("full",)
    results = {variant: {} for variant in variants}
    for kib in (4, 16):
        rng = random.Random(291)
        blocks = rng.sample(range(sizes[2] // 16384), args.syncs)
        edits = [(2, block * 16384, rng.randbytes(kib * 1024)) for block in blocks]
        reference, work, rows = None, {}, defaultdict(list)
        for i in range(len(POLICIES)):
            for j, mode in enumerate(POLICIES[i:] + POLICIES[:i]):
                # Alternate which member of each pair runs first.
                for variant in (variants[::-1] if (i + j) % 2 else variants):
                    root = tmp / f"w{kib}-{i}-{mode}-{variant}"
                    root.mkdir()
                    seed.rename(root / "base")
                    packs, times, counts = trial(root, args, s3, meter, base, sizes,
                                                 edits, mode, variant == "cached")
                    (root / "base").rename(seed)
                    if reference is None:
                        reference = packs
                    require(reference == packs, "workload changed across trials")
                    key = variant, mode
                    require(work.setdefault(key, counts) == counts, "stage costs changed")
                    rows[key].append(times)
        for variant in variants:
            results[variant][kib] = {
                mode: summary(rows[variant, mode], work[variant, mode]) for mode in POLICIES
            }
    require(_fingerprint(args.pack, tmp) == base, "base changed during trials")
    concurrent_pin(s3, meter, reference, base, sizes, edits)
    return dict(base_bytes=sum(sizes.values()), wal="ALOG/02", syncs=args.syncs,
                trials=len(POLICIES), concurrent_pin=True, by_fingerprint=results)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("layer", type=Path)
    parser.add_argument("pack", type=Path)
    parser.add_argument("--compare-cache", action="store_true",
                        help="also run with --cache, including its first fill")
    parser.add_argument("--mib", type=int, default=64)
    parser.add_argument("--syncs", type=int, default=5)
    args = parser.parse_args()
    if not 1 <= args.mib <= 64 or not 2 <= args.syncs <= 8:
        parser.error("expected 1..64 MiB and 2..8 syncs")
    args.layer, args.pack = args.layer.resolve(strict=True), args.pack.resolve(strict=True)
    with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, clear=True):
        os.environ.update(HOME=tmp, TMPDIR=tmp, NO_PROXY="127.0.0.1", AWS_MAX_ATTEMPTS="1",
                          AWS_ACCESS_KEY_ID="testing", AWS_SECRET_ACCESS_KEY="testing",
                          AWS_DEFAULT_REGION="us-east-1", AWS_EC2_METADATA_DISABLED="true",
                          AWS_CONFIG_FILE=os.devnull, AWS_SHARED_CREDENTIALS_FILE=os.devnull)
        with emulator() as (meter, s3, versions):
            result = benchmark(Path(tmp).resolve(), args, meter, s3)
            print(json.dumps(dict(**versions, **result, os=platform.system(),
                                  arch=platform.machine()), indent=2))


if __name__ == "__main__":
    main()
