"""Record declared inputs and compare them across two pinned Astra FS snapshots."""

import argparse
import hashlib
import json
import os
import re
import select
import signal
import stat
import subprocess
import sys
import time

MAX_RECORD = 256 * 1024
MAX_INDEX = 16 * 1024 * 1024


def encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def fingerprint(value):
    return hashlib.sha256(encode(value).encode()).hexdigest()


def index(cli, pin):
    # A negative lookup is evidence only after the entire native index succeeds.
    env = os.environ.copy()
    env.pop("DRIFT_CACHE", None)
    env.pop("DRIFT_CACHE_BYTES", None)
    with subprocess.Popen(
        [*cli, "index", "--", pin],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        env=env,
        start_new_session=True,
    ) as proc:
        data = bytearray()
        deadline = time.monotonic() + 120
        try:
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not select.select([proc.stdout], [], [], remaining)[0]:
                    raise TimeoutError
                block = os.read(proc.stdout.fileno(), 65536)
                if not block:
                    break
                data.extend(block)
                if len(data) > MAX_INDEX:
                    raise ValueError(f"index exceeds 16 MiB for {pin}")
            if proc.wait(timeout=deadline - time.monotonic()):
                raise ValueError(f"cannot load verified index for {pin}")
        except (TimeoutError, subprocess.TimeoutExpired):
            raise ValueError(f"index timed out for {pin}") from None
        finally:
            if proc.poll() is None:
                os.killpg(proc.pid, signal.SIGKILL)
    tree = json.loads(data)
    if not isinstance(tree, dict) or tree.get("", {}).get("kind") != "dir":
        raise ValueError("invalid native index")
    return tree


def validate(requests):
    if not 1 <= len(requests) <= 128:
        raise ValueError("declare 1 to 128 inputs")
    for op, path in requests:
        if op == "list" and path == "":
            continue
        if (
            op not in ("read", "list")
            or not isinstance(path, str)
            or "\0" in path
            or len(path.encode()) > 4095
            or any(p in ("", ".", "..") or len(p.encode()) > 255 for p in path.split("/"))
        ):
            raise ValueError("invalid operation or relative path")
    if len(set(requests)) != len(requests):
        raise ValueError("duplicate input")


def observe(cli, pin, requests, *, recording):
    tree = index(cli, pin)
    listings = {path: [] for op, path in requests if op == "list"}
    for path in tree:
        parent, _, name = path.rpartition("/")
        if name and parent in listings:
            listings[parent].append(name)

    reads = []
    for op, path in sorted(requests):
        entry = tree.get(path, {})
        parent = path.rpartition("/")[0]
        kind = entry.get("kind", "missing")
        if tree.get(parent, {}).get("kind") != "dir":
            kind = "missing_parent"
        state = {"kind": kind}
        if op == "read" and kind == "file":
            # Match native logical equality, independent of packing and timestamps.
            chunks = [loc[:2] for loc in entry["chunks"]]
            state.update(size=entry["size"], mode=entry["mode"], chunks_sha256=fingerprint(chunks))
        elif op == "list" and kind == "dir":
            names = sorted(listings[path])
            state.update(count=len(names), names_sha256=fingerprint(names))
        elif recording and (op != "read" or kind != "missing"):
            raise ValueError(f"cannot record {op} on {kind} at {path!r}")
        reads.append({"op": op, "path": path, "state": state})
    return {"v": 1, "base": pin, "reads": reads}, listings


def compare(before, after):
    old, prior_names = before
    new, current_names = after
    changes = []
    for left, right in zip(old["reads"], new["reads"], strict=True):
        a, b = left["state"], right["state"]
        if a == b:
            continue
        path = left["path"]
        change = {"op": left["op"], "path": path, "before": a, "after": b}
        if b["kind"] == "missing_parent":
            change["reason"] = "parent_changed"
        elif a["kind"] == "missing":
            change["reason"] = "created"
        elif b["kind"] == "missing":
            change["reason"] = "deleted"
        elif a["kind"] != b["kind"]:
            change["reason"] = "type_changed"
        elif left["op"] == "list":
            x, y = set(prior_names[path]), set(current_names[path])
            added, removed = sorted(y - x), sorted(x - y)
            change.update(
                reason="listing",
                added=added[:5],
                removed=removed[:5],
                added_count=len(added),
                removed_count=len(removed),
            )
        else:
            change["reason"] = "content" if a["chunks_sha256"] != b["chunks_sha256"] else "mode"
        changes.append(change)
    status = "stale" if changes else "clean"
    print(
        encode({"status": status, "base": old["base"], "target": new["base"], "changes": changes})
    )
    return 3 if changes else 0


def unique_fields(items):
    obj = dict(items)
    if len(obj) != len(items):
        raise ValueError("duplicate JSON key")
    return obj


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--bin", default="./drift")
    parser.add_argument("--store", default=os.getenv("DRIFT_STORE"))
    commands = parser.add_subparsers(dest="command", required=True)
    record = commands.add_parser("record", help="write declared inputs as JSON", allow_abbrev=False)
    record.add_argument("base")
    record.add_argument(
        "--read",
        action="append",
        default=[],
        metavar="FILE",
        help="regular file or missing name in an existing directory",
    )
    record.add_argument(
        "--list",
        action="append",
        default=[],
        metavar="DIR",
        help="immediate child names, using an empty string for the root",
    )
    check = commands.add_parser("check", help="compare inputs at two pins", allow_abbrev=False)
    check.add_argument("base")
    check.add_argument("target")
    check.add_argument("record", metavar="RECORD.json")
    args = parser.parse_args()
    if not args.store:
        raise ValueError("supply --store or DRIFT_STORE")
    cli = [args.bin, "--store", args.store]
    for pin in (args.base, getattr(args, "target", args.base)):
        if not re.fullmatch("[0-9a-f]{64}", pin):
            raise ValueError("use full lowercase commit IDs")
    if args.command == "record":
        requests = [("read", p) for p in args.read] + [("list", p) for p in args.list]
        validate(requests)
        value, _ = observe(cli, args.base, requests, recording=True)
        body = encode(value)
        if len(body) + 1 > MAX_RECORD:
            raise ValueError("record exceeds 256 KiB")
        print(body)
        return 0

    fd = os.open(args.record, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as f:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("expected a regular read-set file")
        raw = f.read(MAX_RECORD + 1)
    if len(raw) > MAX_RECORD:
        raise ValueError("record exceeds 256 KiB")
    saved = json.loads(raw.decode(), object_pairs_hook=unique_fields)
    if saved["base"] != args.base or saved["v"] != 1 or not isinstance(saved["reads"], list):
        raise ValueError("wrong record version or base")
    requests = [(r["op"], r["path"]) for r in saved["reads"]]
    validate(requests)
    before = observe(cli, args.base, requests, recording=True)
    if encode(saved) != encode(before[0]):
        raise ValueError("record does not match the pinned base")
    return compare(before, observe(cli, args.target, requests, recording=False))


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, KeyError, TypeError, RecursionError) as error:
        print(encode({"status": "error", "reason": str(error)}), file=sys.stderr)
        sys.exit(1)
