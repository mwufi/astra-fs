#!/usr/bin/env python3
"""Measure an offline APACK01 round trip with two real Blood layers.

The writer and exporter must agree on the local WAL format. Only export a
range acknowledged by SYNC, and advance the cursor only after a conditional
head update succeeds. Each peer needs an immutable, independently fingerprinted
base and a trusted (digest, sequence) anchor. Verify the entire suffix before
writing to an isolated layer. Discard the layer on write or sync failure.

The in-memory store has conditional writes, consistent reads and no checksum
receipts. Request sizes are object body bytes, excluding headers and network
costs. Wall times include native process startup for each export and readback.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import random
import subprocess
import sys
import tempfile
from pathlib import Path
from time import perf_counter_ns

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from labs.layer_sync import apply, publish
from scripts.layer_client import Layer

MIB = 1 << 20
BUCKET, PREFIX = "offline", "trial"


class Rejected(Exception):
    def __init__(self, status):
        self.response = {
            "Error": {"Code": str(status)},
            "ResponseMetadata": {"HTTPStatusCode": status},
        }


class Memory:
    """Minimal boto-shaped store. Count failed attempts as well as successes."""

    def __init__(self):
        self.objects = {}
        self.calls = []

    def record(self, method, bucket, key, n, status):
        if bucket != BUCKET or not key.startswith(PREFIX + "/"):
            raise ValueError("unexpected storage scope")
        kind = "head" if key == PREFIX + "/refs/layer" else "pack"
        self.calls.append(dict(method=method, object=kind, bytes=n, status=status))
        if status != 200:
            raise Rejected(status)

    def get_object(self, *, Bucket, Key):
        body, tag = self.objects.get(Key, (b"", None))
        self.record("GET", Bucket, Key, len(body), 200 if tag else 404)
        return dict(Body=io.BytesIO(body), ContentLength=len(body), ETag=tag)

    def put_object(self, *, Bucket, Key, Body, **condition):
        old = self.objects.get(Key)
        if Key == PREFIX + "/refs/layer":
            if len(Body) != 32:
                raise ValueError("invalid head")
        elif Key != PREFIX + "/layers/" + hashlib.sha256(Body).hexdigest():
            raise ValueError("invalid immutable object")
        ok = (old is None and condition == {"IfNoneMatch": "*"}) or (
            old is not None and Key == PREFIX + "/refs/layer" and condition == {"IfMatch": old[1]}
        )
        self.record("PUT", Bucket, Key, len(Body), 200 if ok else 412)
        tag = f'"v{len(self.calls)}"'
        self.objects[Key] = Body, tag
        return dict(ETag=tag)


def _timed(row, name, fn, *args):
    start = perf_counter_ns()
    result = fn(*args)
    row[name + "_ms"] = round((perf_counter_ns() - start) / 1e6, 3)
    return result


def _tool(binary, *args):
    result = subprocess.run([binary, *args], env={}, timeout=120, capture_output=True)
    if result.returncode:
        raise RuntimeError("exporter rejected the input. Check writer and exporter WAL versions.")
    return result.stdout


def _fingerprint(pack, root):
    raw = _tool(pack, "fingerprint", root)
    fingerprint = bytes.fromhex(raw.decode("ascii"))
    if len(fingerprint) != 32 or raw != fingerprint.hex().encode() + b"\n":
        raise ValueError("invalid base fingerprint")
    return fingerprint


def _write(writer, edits):
    for fid, offset, data in edits:
        if writer.write(fid, offset, data) != len(data):
            raise OSError("short layer write")
    writer.sync()


def _validate(raw, base, sizes, parent, seq, edits):
    digest = hashlib.sha256(raw).digest()
    if apply.parse_pack(raw, digest, base, sizes) != (parent, seq, edits):
        raise ValueError("export differs from the acknowledged writes")
    return digest


def _verify(binary, root, model):
    # An independent observer replays only durable batches.
    with Layer(binary, root, readonly=True) as observer:
        for fid, data in model.items():
            if observer.size(fid) != len(data):
                raise ValueError("peer file length changed")
            for offset in range(0, len(data), 4 * MIB):
                part = memoryview(data)[offset:offset + 4 * MIB]
                if observer.read(fid, offset, len(part)) != part:
                    raise ValueError("peer bytes differ from the write model")


def _chain(mirror, head, anchor, seq, base, sizes):
    # The receiver names immutable keys. Mirror.fetch accepts raw digests.
    def fetch(key):
        return mirror.fetch(bytes.fromhex(key.removeprefix("layers/")))

    return apply.verify_chain(fetch, head, anchor, seq, base, sizes)


def _receive(mirror, expected, anchor, seq, base, sizes):
    head, _ = mirror.load()
    if head != expected:
        raise publish.Conflict("peer observed another head")
    return _chain(mirror, head, anchor, seq, base, sizes)


def _workload(rng, sizes):
    for name in ("single", "rewrite_1", "rewrite_2"):
        yield name, [(2, 4093, rng.randbytes(4096))]
    edits = []
    for n in range(128):
        fid = 2 if n % 2 else 10
        offset = rng.randrange(sizes[fid] - 4096 + 1)
        edits.append((fid, offset, rng.randbytes(4096)))
    yield "batch", edits


def _retry(store, writer, peer, head, previous, raw, seq, base, sizes):
    start = len(store.calls)
    if writer.publish(raw, previous) != head:
        raise ValueError("exact retry changed the head")
    if any(call["method"] == "PUT" for call in store.calls[start:]):
        raise ValueError("exact retry issued a write")
    if _receive(peer, head[0], head[0], seq, base, sizes) != (seq, []):
        raise ValueError("peer replayed an acknowledged object")
    return store.calls[start:]


def _conflict(store, peer, rival, stale, head, divergent, seq, base, sizes):
    start = len(store.calls)
    try:
        rival.publish(divergent, stale)
    except publish.Conflict:
        pass
    else:
        raise ValueError("stale publisher succeeded")
    if peer.load() != head:
        raise ValueError("conditional write changed the winner")
    # Check both rollback and a newer head that does not extend the rival's fork.
    fork = hashlib.sha256(divergent).digest()
    for tip, anchor, number in ((stale[0], head[0], seq), (head[0], fork, 2)):
        try:
            _chain(peer, tip, anchor, number, base, sizes)
        except ValueError:
            continue
        raise ValueError("peer accepted a stale or unrelated head")
    return store.calls[start:]


def run(layer, pack, mib=8, peer_layer=None):
    if not 1 <= mib <= 256:
        raise ValueError("base size must be 1 through 256 MiB")
    peer_layer = peer_layer or layer
    store = Memory()
    rng = random.Random(712)
    sizes = {2: mib * MIB // 2, 10: mib * MIB // 2}
    model = {fid: bytearray(rng.randbytes(n)) for fid, n in sizes.items()}
    report = dict(protocol="APACK01", store="memory", base_bytes=sum(sizes.values()), rounds=[])
    with tempfile.TemporaryDirectory(prefix="layer-roundtrip-") as tmp:
        src, dst = (Path(tmp).resolve() / name for name in ("writer", "peer"))
        for root in (src, dst):
            (root / "base").mkdir(parents=True)
            for fid, data in model.items():
                (root / "base" / str(fid)).write_bytes(data)
        if any((src / "base" / str(i)).samefile(dst / "base" / str(i)) for i in model):
            raise ValueError("shared base identity")
        base = _timed(report, "writer_fingerprint", _fingerprint, pack, src)
        if base != _timed(report, "peer_fingerprint", _fingerprint, pack, dst):
            raise ValueError("different base fingerprints")
        report["base_fingerprint"] = base.hex()
        writer, peer, rival = (
            publish.Mirror(store, BUCKET, PREFIX, base=base, sizes=sizes) for _ in range(3)
        )
        head = writer.load()
        report["initial_requests"] = store.calls.copy()
        seq = 0
        anchor = publish.ZERO
        opening = perf_counter_ns()
        with Layer(layer, src) as sender, Layer(peer_layer, dst) as receiver:
            for fid, size in sizes.items():
                if sender.size(fid) != size or receiver.size(fid) != size:
                    raise ValueError("unexpected base size")
            log = src / "layer.wal"
            cursor = log.stat().st_size
            report["initial_wal_bytes"] = cursor
            report["open_ms"] = round((perf_counter_ns() - opening) / 1e6, 3)
            for name, edits in _workload(rng, sizes):
                row = dict(case=name, edits=len(edits), edit_bytes=sum(len(e[2]) for e in edits))
                started = perf_counter_ns()
                _timed(row, "driver_sync", _write, sender, edits)
                end = log.stat().st_size
                previous = head
                raw = _timed(row, "export", _tool, pack, src, str(cursor), str(end),
                             previous[0].hex(), str(seq + 1))
                row.update(wal_bytes=end - cursor, pack_bytes=len(raw))
                digest = _timed(row, "validate", _validate, raw, base, sizes,
                                previous[0], seq + 1, edits)
                start = len(store.calls)
                head = _timed(row, "publish", writer.publish, raw, previous)
                if head[0] != digest:
                    raise ValueError("unexpected published digest")
                row["publish_requests"] = store.calls[start:]
                last, cursor = cursor, end
                start = len(store.calls)
                number, incoming = _timed(row, "fetch_verify", _receive, peer, head[0],
                                          anchor, seq, base, sizes)
                row["peer_requests"] = store.calls[start:]
                if number != seq + 1 or incoming != edits:
                    raise ValueError("unexpected sequence or portable edits")
                _timed(row, "apply_sync", apply.apply_edits, receiver, incoming)
                row["through_peer_sync_ms"] = round((perf_counter_ns() - started) / 1e6, 3)
                for fid, offset, data in edits:
                    model[fid][offset:offset + len(data)] = data
                _timed(row, "readback", _verify, peer_layer, dst, model)
                anchor = head[0]
                seq = row["verified_sequence"] = number
                report["rounds"].append(row)
                if seq == 1:
                    start = len(store.calls)
                    stale = rival.load()
                    if stale != head:
                        raise ValueError("rival did not observe the first revision")
                    report["rival_requests"] = store.calls[start:]
        # A second publisher retained the first ETag. Export a distinct child
        # of that revision, forcing a real failed conditional head replacement.
        divergent = _timed(report, "fork_export", _tool, pack, src, str(last), str(cursor),
                           stale[0].hex(), "2")
        report["retry_requests"] = _timed(report, "retry", _retry, store, writer, peer, head,
                                           previous, raw, seq, base, sizes)
        report["conflict_requests"] = _timed(report, "conflict", _conflict, store, peer, rival,
                                              stale, head, divergent, seq, base, sizes)
        report["checks"] = dict(exact_retry=True, rejected_conflict=True,
                                rejected_rollback=True, rejected_fork=True)
        if any(_fingerprint(pack, root) != base for root in (src, dst)):
            raise ValueError("base file changed")
        report["requests"] = len(store.calls)
        report["body_bytes"] = sum(call["bytes"] for call in store.calls)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("layer", type=Path, help="path to astra-layer")
    parser.add_argument("pack", type=Path, help="path to a compatible astra-pack")
    parser.add_argument("--peer-layer", type=Path, help="optional different peer build")
    parser.add_argument("--mib", type=int, default=8, help="total base MiB per peer (default 8)")
    args = parser.parse_args()
    try:
        report = run(args.layer.resolve(), args.pack.resolve(), args.mib,
                     args.peer_layer.resolve() if args.peer_layer else None)
    except (ValueError, OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
        parser.error(str(exc))
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
