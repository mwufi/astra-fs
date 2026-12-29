"""Time a native import against a delayed, disk-backed synthetic R2 session."""

import argparse
import hashlib
import io
import json
import resource
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parents[1])]
import r2_native

from reference.driftfs.repo import Repo
from reference.driftfs.store import LocalStore, S3Store

MIB = 1 << 20
PACK = 4 * MIB
URI = "s3://benchmark/isolated"


class DelayedSDK:
    """A fresh synthetic namespace. No payloads accumulate in the request log."""

    def __init__(self, root, delay=0):
        self.disk = LocalStore(root / "objects")
        empty = root / "empty"
        empty.mkdir()
        self.base = Repo(self.disk).push("main", empty).id
        self.etag = self.disk.read_ref("refs/main")[1]
        self.store = S3Store("benchmark", "isolated", client=self)
        self.delay = delay
        self.lock = threading.Lock()
        self.writes = []
        self.active = self.peak = self.completed = self.downloaded = 0

    def key(self, bucket, key):
        if bucket != "benchmark" or not key.startswith("isolated/"):
            raise ValueError("unexpected workspace")
        return key.removeprefix("isolated/")

    def get_object(self, *, Bucket, Key, Range=None):
        key = self.key(Bucket, Key)
        data = self.disk.get(key)
        result = {"ETag": hashlib.sha256(data).hexdigest()}
        if Range:
            start, end = map(int, Range.removeprefix("bytes=").split("-"))
            result["ContentRange"] = f"bytes {start}-{end}/{len(data)}"
            data = data[start : end + 1]
        if key.startswith("packs/"):
            self.downloaded += len(data)
        return dict(result, Body=io.BytesIO(data), ContentLength=len(data))

    def upload(self, key, body):
        if len(body) != PACK:
            raise AssertionError("expected one 4 MiB pack per fixture file")
        time.sleep(self.delay)
        self.disk.put(key, body)

    def put_object(self, *, Bucket, Key, Body, IfNoneMatch=None, IfMatch=None):
        key = self.key(Bucket, Key)
        kind = key.split("/")[0]
        with self.lock:
            self.writes.append((kind, self.completed))
            if kind == "packs":
                self.active += 1
                self.peak = max(self.active, self.peak)
        if kind == "refs":
            if key != "refs/main" or IfNoneMatch is not None or IfMatch != self.etag:
                raise AssertionError("missing or incorrect final CAS condition")
            return {"ETag": self.disk.cas(key, IfMatch, Body)}
        digest = hashlib.sha256(Body).hexdigest()
        if key != f"{kind}/{digest[:2]}/{digest}" or IfNoneMatch != "*" or IfMatch is not None:
            raise AssertionError("invalid immutable upload")
        if kind == "packs":
            try:
                self.upload(key, Body)
            finally:
                with self.lock:
                    self.active -= 1
            with self.lock:
                self.completed += 1
        else:
            self.disk.put(key, Body)
        return {"ETag": digest}


def fixture(root, count):
    source = root / "source"
    source.mkdir()
    for i in range(count):
        data = hashlib.shake_256(i.to_bytes(8, "little")).digest(PACK)
        (source / f"part-{i:06d}").write_bytes(data)
        del data
    return source


def rss_mib(who):
    return round(resource.getrusage(who).ru_maxrss / (MIB if sys.platform == "darwin" else 1024), 1)


def measure(binary, root, count, delay_ms, width):
    source = fixture(root, count)
    sdk = DelayedSDK(root, delay_ms / 1000)
    cmd = [binary, "--store", URI]
    with r2_native.transport(sdk.store, pack_puts=width):
        start = time.monotonic()
        result = subprocess.run(
            [*cmd, "import", source, "asset", "--base", sdk.base],
            capture_output=True,
            check=True,
            timeout=60 + count * (1 + delay_ms / 1000),
        )
        seconds = time.monotonic() - start
        helper = rss_mib(resource.RUSAGE_SELF)
        engine = rss_mib(resource.RUSAGE_CHILDREN)
    pin = result.stdout.strip()
    kinds = [kind for kind, _ in sdk.writes]
    if (
        not 1 <= sdk.peak <= width
        or kinds != ["packs"] * count + ["pages"] * kinds.count("pages") + ["commits", "refs"]
        or "pages" not in kinds
        or any(n != count for _, n in sdk.writes[count:])
        or sdk.disk.get("refs/main") != pin
        or sdk.downloaded
    ):
        raise AssertionError("invalid upload order, concurrency or ref")
    target = root / "cold"
    with r2_native.transport(sdk.store):
        subprocess.run(
            [*cmd, "checkout", pin, target],
            check=True,
            timeout=60 + count,
            stdout=subprocess.DEVNULL,
        )
    for path in source.iterdir():
        if (target / "asset" / path.name).read_bytes() != path.read_bytes():
            raise AssertionError("cold readback mismatch")
    if sdk.downloaded != count * PACK:
        raise AssertionError("unexpected pack traffic")
    return {
        "pack_puts": width,
        "peak_puts": sdk.peak,
        "packs": count,
        "delay_ms": delay_ms,
        "seconds": round(seconds, 3),
        "mib_s": round(count * PACK / MIB / seconds, 2),
        "helper_peak_mib": helper,
        "blood_peak_mib": engine,
        "cold_verified_mib": sdk.downloaded // MIB,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary", type=Path)
    parser.add_argument("--pack-puts", type=int, choices=range(1, 5), default=1)
    parser.add_argument("--packs", type=int, default=16)
    parser.add_argument("--delay-ms", type=int, default=200)
    args = parser.parse_args()
    if args.packs < 1 or args.delay_ms < 0:
        parser.error("expected a positive pack count and nonnegative latency")
    with tempfile.TemporaryDirectory() as tmp:
        result = measure(
            args.binary.resolve(strict=True), Path(tmp).resolve(strict=True), args.packs, args.delay_ms, args.pack_puts
        )
    print(json.dumps(result))


if __name__ == "__main__":
    main()
