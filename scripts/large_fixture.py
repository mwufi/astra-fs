"""Check a 4 KiB edit of a 512 MiB asset under a 256 MiB Linux address-space limit per CLI."""

import argparse
import hashlib
import json
import os
import random
import resource
import subprocess
import tempfile
import time
from pathlib import Path

MIB = 1 << 20
SIZE = 512 * MIB
LIMIT = 256 * MIB


def set_limit():
    resource.setrlimit(resource.RLIMIT_AS, (LIMIT, LIMIT))


def require(ok, message):
    if not ok:
        raise RuntimeError(message)


def digest(path):
    with open(path, "rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def exercise(binary, work):
    src = work / "src"
    src.mkdir()
    asset = src / "asset"
    rng = random.Random(28307)
    env = {key: value for key, value in os.environ.items() if not key.startswith("DRIFT_")}
    env["DRIFT_STORE"] = str(work / "store")
    report = dict(source_bytes=SIZE, address_space_limit_bytes=LIMIT, binary_sha256=digest(binary))
    with asset.open("wb") as file:
        for _ in range(SIZE // MIB):
            file.write(rng.randbytes(MIB))

    def run(name, *args):
        start = time.monotonic()
        p = subprocess.run(
            [binary, "--stats", *args],
            capture_output=True,
            env=env,
            preexec_fn=set_limit,
            timeout=180,
        )
        if p.returncode:
            raise RuntimeError((name, p.stderr[-1024:]))
        report[name] = dict(seconds=round(time.monotonic() - start, 3), **json.loads(p.stderr))
        return p.stdout.strip() if args[0] != "cat" else p.stdout

    report["original_sha256"] = digest(asset)
    base = run("push", "push", src)
    run("verify_base", "verify", base)
    off = SIZE // 2 - 144
    with asset.open("r+b") as f:
        f.seek(off)
        old = f.read(4096)
        new = rng.randbytes(4096)
        f.seek(off)
        f.write(new)
    expected = digest(asset)
    require(expected != report["original_sha256"], "fixture did not change")
    head = run("replace", "replace", "asset", asset, "--base", base)
    for name, pin, body in [("pinned_sparse", base, old), ("new_sparse", head, new)]:
        require(
            run(name, "cat", pin, "asset", "--offset", str(off), "--length", "4096") == body,
            f"wrong bytes for {name}",
        )
        require(report[name]["get_bytes"] < 8 * MIB, "excessive sparse transfer")
    require(report["replace"]["put_bytes"] < SIZE // 8, "replacement lost deduplication")
    run("history", "verify", head, "--history")
    run("checkout", "checkout", head, work / "out")
    require(digest(work / "out/asset") == expected, "cold restore differs")
    report["expected_sha256"] = expected
    report["patched_bytes"] = 4096
    report["peak_child_rss_kib"] = resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss
    report["outcome"] = "Verified both revisions and exact cold restore"
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary", type=Path)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as tmp:
        print(json.dumps(exercise(args.binary.resolve(strict=True), Path(tmp)), indent=2))
