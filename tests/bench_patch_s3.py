"""Measure /head and /patch through Blood against loopback Moto (docs/GATEWAY-S3.md).

python3 -IB tests/bench_patch_s3.py --bin ./drift --writes 21
Cold is the first pair on a fresh gateway. Warm pairs reuse the HTTP connection
and gateway cache. Each patch launches Blood. The desktop socket reuses the SDK,
or --worker starts a new SDK per patch. --no-receipt isolates commit-only POSTs
and excludes the legacy client's tree reload. No FUSE, journal or disk barrier.
GET and PUT bytes count object payloads. Setup and verification are untimed.
"""

import argparse
import base64
import contextlib
import io
import json
import os
import random
import sys
import tempfile
import threading
from collections import Counter
from pathlib import Path
from time import perf_counter_ns
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from bench_patch_receipt import BLOCK, IMAGE, seed
from drive_contention import astra, astra_auth, astra_gateway, check
from gateway_s3 import BUCKET, PREFIX, STORE, emulator
from bridges.cloud.origin import content_id
from mac.Local.r2_native import transport
from reference.driftfs.cache import digest
from reference.driftfs.repo import Repo


@contextlib.contextmanager
def gateway(home, args):
    auth = ["--auth-file", str(home / "users.json")]
    with contextlib.redirect_stdout(io.StringIO()):
        check(astra_auth.main(["init", *auth, "--output-dir", str(home / "keys")]) == 0, "auth")
    opts = astra_gateway.options([*auth, "--bin", str(args.bin.resolve(strict=True)),
                                  "--store", STORE, "--state", str(home / "state"), "--port", "0"])
    with astra_gateway.serve(opts) as server, (
        contextlib.nullcontext() if args.worker else transport(server.origin.repo.io.store)
    ):
        url = f"http://127.0.0.1:{server.server_port}"
        thread = threading.Thread(target=server.serve_forever, args=(0.05,))
        thread.start()
        try:
            with contextlib.closing(astra.Gateway(url, home / "keys/agent.token")) as api:
                yield api
        finally:
            server.shutdown()
            thread.join()


def verify(image, original, records):
    repo = Repo(STORE)
    pin = records[-1][1]["commit"]
    check(repo.head("main")[0] == pin, "stale write changed the tip")
    check(repo.snapshot(pin).read("image") == image, "incorrect final bytes")
    check(digest(repo.snapshot(records[0][0]["base"]).read("image")) == original, "changed seed")
    for request, reply in records:
        saved = repo.snapshot(reply["commit"])
        row = saved.entry("image")
        check(saved.commit["parents"] == [request["base"]]
              and saved.commit["message"] == request["message"], "wrong lineage")
        check(row["size"] == IMAGE and row["mode"] == 0o644, "wrong metadata")
        part, = request["parts"]
        offset, data = part["offset"], base64.b64decode(part["data"])
        check(saved.read("image", offset, BLOCK) == data, "bad pinned bytes")
        if "receipt" in reply:
            content = content_id(row)
            checks = [[offset, BLOCK, digest(data)]]
            binding = [1, "main", request["base"], saved.id, request["message"], "image",
                       IMAGE, IMAGE, row["mode"], row["mtime"], content, checks]
            receipt = dict(v=1, mtime=row["mtime"], content_id=content,
                           binding=digest(astra.encode(binding)))
            check(reply["receipt"] == receipt and type(reply["receipt"]["v"]) is int
                  and type(reply["receipt"]["mtime"]) is int, "bad receipt")


def summary(samples, sizes):
    def latency(times):
        ordered = sorted(times)
        return {f"p{p}": round(ordered[(p * len(ordered) - 1) // 100] / 1e6, 3) for p in (50, 95)}

    counts = Counter()
    for phases, _, _ in samples:
        for phase, events in phases.items():
            for event in events:
                read = event.method == "GET"
                check(event.status in (200, 206) and (read or event.method == "PUT"), str(event))
                kind = event.key.partition("/")[0]
                size = event.size if read else sizes[event.key]
                counts[event.method] += 1
                counts[f"{event.method}_bytes"] += size
                if kind == "packs":
                    counts[f"{event.method}_pack_bytes"] += size
                if read:
                    counts[f"{phase}_GET_{kind}"] += 1
                    counts["patch_GET"] += phase != "head"
                    counts["after_cas_GET"] += phase == "after_cas"
                    counts["after_cas_GET_bytes"] += size if phase == "after_cas" else 0
                else:
                    counts[f"PUT_{kind}"] += 1
    return dict(writes=len(samples), per_write={k: n / len(samples) for k, n in counts.items()},
                head_ms=latency(h for _, h, _ in samples),
                patch_ms=latency(p for _, _, p in samples),
                total_ms=latency(h + p for _, h, p in samples))


def measure(home, args, meter, s3):
    base, image = seed(STORE, 1)
    original = digest(image)
    rng = random.Random(42)
    pin, records, samples = base, [], []
    headers = None if args.no_receipt else {"X-Astra-Patch-Receipt": "1"}
    with gateway(home, args) as api:
        meter.take()
        for i in range(args.writes):
            offset = i * (IMAGE // BLOCK) // args.writes * BLOCK
            data = rng.randbytes(BLOCK)
            part = dict(offset=offset, data=base64.b64encode(data).decode())
            request = dict(branch="main", base=pin, message=f"write {i}", path="image",
                           keep=IMAGE, size=IMAGE, parts=[part])
            start = perf_counter_ns()
            tip = api.head("main")
            elapsed = perf_counter_ns() - start
            head = meter.take()
            check(tip == pin, "stale head")
            start = perf_counter_ns()
            reply = api.json("patch", request, repeat=False, headers=headers)
            patch_ns = perf_counter_ns() - start
            post = meter.take()
            refs = [j for j, e in enumerate(post) if e.method == "PUT" and e.key == "refs/main"]
            check(len(refs) == 1 and post[refs[0]].match not in (None, "", "*"),
                  "expected one conditional publication")
            split = refs[0] + 1
            after = post[split:]
            check(all(e.method == "GET" for e in head + after), "write outside publication")
            if args.expect_post_cas_gets is not None:
                check(len(after) == args.expect_post_cas_gets,
                      f"expected {args.expect_post_cas_gets} post-CAS reads, got {len(after)}")
            phases = dict(head=head, publish=post[:split], after_cas=after)
            samples.append((phases, elapsed, patch_ns))
            fields = {"commit"} if args.no_receipt else {"commit", "receipt"}
            check(reply.keys() == fields, "wrong receipt negotiation")
            pin = astra.commit(reply["commit"])
            records.append((request, reply))
            image[offset:offset + BLOCK] = data
        stale_part = dict(offset=0, data=base64.b64encode(b"x" * BLOCK).decode())
        try:
            api.json("patch", dict(request, base=base, message="stale", parts=[stale_part]),
                     repeat=False, headers=headers)
        except astra.Conflict:
            stale = meter.take()
            check(all(e.method == "GET" for e in stale)
                  and any(e.key == "refs/main" for e in stale), "expected a read-only stale check")
        else:
            raise AssertionError("accepted stale base")
    verify(image, original, records)
    # PUT response bodies are empty. Sum actual stored sizes, including each 64-byte ref.
    pages = s3.get_paginator("list_objects_v2").paginate(Bucket=BUCKET, Prefix=PREFIX + "/")
    sizes = {o["Key"].removeprefix(PREFIX + "/"): o["Size"] for p in pages for o in p["Contents"]}
    return dict(files=1, image_bytes=IMAGE, write_bytes=BLOCK, cold=summary(samples[:1], sizes),
                warm=summary(samples[1:], sizes), stale_gets=len(stale),
                receipt=not args.no_receipt, sdk="worker" if args.worker else "socket")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bin", default=Path("./drift"), type=Path)
    parser.add_argument("--writes", default=21, type=int)
    parser.add_argument("--expect-post-cas-gets", type=int, help="2 for pinned reads, 0 for native")
    parser.add_argument("--worker", action="store_true")
    parser.add_argument("--no-receipt", action="store_true")
    args = parser.parse_args()
    if not 2 <= args.writes <= IMAGE // BLOCK:
        parser.error(f"expected 2..{IMAGE // BLOCK} writes")
    with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, clear=True):
        os.environ.update(PATH=str(Path(sys.executable).parent) + os.pathsep + os.defpath,
                          HOME=tmp, TMPDIR=tmp, LANG="C.UTF-8", NO_PROXY="127.0.0.1",
                          AWS_ACCESS_KEY_ID="testing", AWS_SECRET_ACCESS_KEY="testing",
                          AWS_DEFAULT_REGION="us-east-1", AWS_EC2_METADATA_DISABLED="true",
                          AWS_CONFIG_FILE=os.devnull, AWS_SHARED_CREDENTIALS_FILE=os.devnull)
        with emulator() as (meter, s3, versions):
            result = measure(Path(tmp), args, meter, s3)
            print(json.dumps({**versions, **result}, sort_keys=True))


if __name__ == "__main__":
    main()
