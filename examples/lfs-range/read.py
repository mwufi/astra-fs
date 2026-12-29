"""Read one Git LFS pointer range at a trusted Astra commit into a new file."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
import astra
from astra import require
from checkout_plan import Invalid, Once


POINTER = re.compile(
    rb"version https://git-lfs\.github\.com/spec/v1\n"
    rb"oid sha256:([0-9a-f]{64})\nsize ([1-9][0-9]{0,18})\n"
)
ENV = {"PATH": os.defpath, "LANG": "C"}  # No provider, credentials or cache overrides.


def pointer(path):
    with astra.regular(path) as source:
        match = POINTER.fullmatch(source.read(1025))
    require(match, "expected a canonical, nonempty Git LFS v1 pointer")
    oid, size = match[1].decode("ascii"), int(match[2])
    require(astra.number(size), "pointer size exceeds signed 64-bit limit")
    return oid, size


def decimal(value):
    require(re.fullmatch(r"0|[1-9][0-9]{0,18}", value), "expected unsigned decimal bytes")
    return int(value)


def stats(raw):
    counts = astra.decode(raw)
    fields = ("gets", "get_bytes", "cache_hits", "puts", "put_bytes")
    require(all(astra.number(counts[k]) for k in fields)
            and counts["puts"] == counts["put_bytes"] == counts["cache_hits"] == 0,
            "expected uncached read-only native statistics")
    return {k: counts[k] for k in ("gets", "get_bytes")}


def inspect(command, pin, path, size, oid):
    result = subprocess.run([*command, "stat", "--", pin, path], env=ENV, stdin=subprocess.DEVNULL,
                            capture_output=True, timeout=120)
    require(result.returncode == 0, "pinned object missing or metadata verification failed")
    rows = astra.decode(result.stdout)
    require(list(rows) == [path] and rows[path]["kind"] == "file", "expected the exact regular file")
    entry = rows[path]
    require(astra.number(entry["size"]) and entry["size"] == size, "pointer size mismatch")
    chunks = entry["chunks"]
    require(chunks and sum(chunk[1] for chunk in chunks) == size, "invalid Astra chunk sizes")
    if len(chunks) == 1:
        require(chunks[0][0] == oid, "single-chunk digest differs from the Git LFS OID")
    return stats(result.stderr)


def read(command, pin, path, offset, length, out):
    digest = hashlib.sha256()
    args = [*command, "cat", "--offset", str(offset), "--length", str(length), "--", pin, path]
    # A damaged later frame can make Blood fail after it has emitted a prefix.
    with tempfile.TemporaryFile() as log, subprocess.Popen(
        args, env=ENV, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=log,
    ) as proc:
        received = 0
        for block in iter(lambda: proc.stdout.read(1 << 20), b""):
            received += len(block)
            require(received <= length, "native range exceeded requested length")
            digest.update(block)
            out.write(block)
        require(proc.wait() == 0, "pinned range failed native verification or I/O")
        require(received == length, "short native range")
        log.seek(0)
        return digest.hexdigest(), stats(log.read(4097))


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("pointer", type=Path)
    parser.add_argument("--bin", action=Once, help="trusted drift executable (DRIFT_BIN or repo build)")
    parser.add_argument("--store", action=Once, help="local Astra store (default ASTRA_LFS_STORE)")
    parser.add_argument("--commit", action=Once, required=True, help="full lowercase Astra commit ID")
    parser.add_argument("--offset", action=Once, required=True, type=decimal)
    parser.add_argument("--length", action=Once, required=True, type=decimal)
    parser.add_argument("--range-sha256", action=Once, help="independent expected digest of the requested bytes")
    parser.add_argument("-o", "--output", action=Once, required=True, help="new file in an existing directory")
    args = parser.parse_args()
    pin = astra.commit(args.commit)
    oid, size = pointer(args.pointer)
    start, length = args.offset, args.length
    require(0 < length <= size - start, "expected a nonempty range within the pointer size")
    if args.range_sha256 is not None:
        require(astra.COMMIT.fullmatch(args.range_sha256), "invalid range SHA-256")
    path = f"lfs/{oid[:2]}/{oid[2:4]}/{oid}"
    root = args.store if args.store is not None else os.getenv("ASTRA_LFS_STORE")
    require(root and ":" not in root and not root.startswith("//"), "expected a local Astra store directory")
    store = Path(root).resolve(strict=True)
    require(store.is_dir(), "expected an existing local store directory")
    binary = Path(args.bin or os.getenv("DRIFT_BIN") or ROOT / "drift").resolve(strict=True)
    command = [binary, "--store", store, "--stats"]

    parent, name = Path(args.output).parent, os.path.basename(args.output)
    require(name not in ("", ".", "..", "-"), "expected a new output filename")
    dest = parent.resolve(strict=True)
    require(not any(p.samefile(store) for p in (dest, *dest.parents)), "keep output outside the store")
    full = length == size
    with astra.folder(parent) as directory, astra.output(directory, name) as out:
        stat = inspect(command, pin, path, size, oid)
        checksum, cat = read(command, pin, path, start, length, out)
        if full:
            require(checksum == oid, "complete object SHA-256 differs from the Git LFS OID")
        if args.range_sha256 is not None:
            require(checksum == args.range_sha256, "range SHA-256 mismatch")
        # Both pinned commands load the same commit and single metadata page.
        metadata = {k: 2 * stat[k] for k in stat}
        packs = {k: cat[k] - stat[k] for k in stat}
        total = {k: cat[k] + stat[k] for k in stat}
        require(stat["gets"] == 2 and stat["get_bytes"] > 0 and packs["gets"] > 0
                and length <= packs["get_bytes"] <= size, "inconsistent native read counters")
    print(json.dumps(dict(commit=pin, oid=oid, path=path, size=size, offset=start, length=length,
                          range_sha256=checksum, full_oid_verified=full,
                          metadata=metadata, packs=packs, total=total), sort_keys=True))


if __name__ == "__main__":
    try:
        main()
    except (astra.Error, Invalid) as exc:
        sys.exit(f"lfs-range: {exc}")
    except FileExistsError:
        sys.exit("lfs-range: destination already exists")
    except OSError as exc:
        sys.exit(f"lfs-range: local file operation failed ({exc.strerror})")
    except (ValueError, KeyError, IndexError, TypeError, RecursionError, subprocess.TimeoutExpired):
        sys.exit("lfs-range: invalid or incomplete native response")
