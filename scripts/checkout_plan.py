"""Preview cold Astra FS checkout costs for exact files at a trusted commit."""

import argparse
import json
import os
import posixpath
import re
import subprocess
import sys
import tempfile
from pathlib import Path


class Invalid(Exception):
    pass


ERRORS = (
    OSError,
    ValueError,
    TypeError,
    KeyError,
    AttributeError,
    RecursionError,
    IndexError,
    subprocess.TimeoutExpired,
)


def require(ok, message):
    if not ok:
        raise Invalid(message)


class Once(argparse.Action):
    def __call__(self, parser, namespace, values, option_string=None):
        require(getattr(namespace, self.dest) is None, f"repeated {option_string}")
        setattr(namespace, self.dest, values)


def unique(pairs):
    obj = dict(pairs)
    require(len(obj) == len(pairs), "duplicate JSON key")
    return obj


def reject_number(_):
    raise Invalid("unexpected number in scanner report")


def safe(path):
    return (
        isinstance(path, str)
        and path.isprintable()
        and len(path.encode()) <= 4095
        and not any(c in path for c in "\\:*?[]")
        and all(
            piece not in ("", ".", "..") and piece.strip() == piece and len(piece.encode()) <= 255
            for piece in path.split("/")
        )
    )


def blender_paths(report, pin):
    bad = "expected a reviewed, unambiguous astra-blender-inputs-v1 report"
    require(report.is_file() and not report.is_symlink(), bad)
    with report.open("rb") as stream:
        raw = stream.read((1 << 20) + 1)
    require(len(raw) <= 1 << 20, "scanner report exceeds 1 MiB")
    data = json.loads(raw.decode(), object_pairs_hook=unique, parse_constant=reject_number)
    require(data["schema"] == "astra-blender-inputs-v1" and data["issues"] == [], bad)
    require(isinstance(data["blender"], str) and data["blender"], bad)
    require(data["claimed_commit"] == pin, "scanner pin mismatch")
    require(data["offline_verified"] is False and isinstance(data["dependencies"], list), bad)
    entry = data["entry"]
    require(safe(entry) and entry.lower().endswith(".blend"), bad)
    selected = {entry}
    libraries = {}
    for row in data["dependencies"]:
        require(row["kind"] in ("library", "image") and row["status"] in ("present", "packed"), bad)
        require(isinstance(row["name"], str) and isinstance(row["raw"], str), bad)
        if row["kind"] == "image":
            require(row["source"] == "FILE", bad)
        else:
            require(row["owner"] == entry and safe(row["linked_from"]), bad)
        if row["status"] == "packed":
            require(row["path"] is None, bad)
            continue
        name, owner, ref = row["path"], row["owner"], row["raw"]
        require(
            safe(name) and safe(owner) and ref.startswith("//") and not ref.startswith("///"), bad
        )
        require(posixpath.normpath(posixpath.join(posixpath.dirname(owner), ref[2:])) == name, bad)
        require(not any(token in ref for token in ("<UDIM>", "<UVTILE>", "#", "\\")), bad)
        selected.add(name)
        if row["kind"] == "library":
            require(name != entry and name not in libraries, bad)
            libraries[name] = row["linked_from"]
    require(len(selected) <= 128, bad)
    # A library's raw path is rebased to the entry, its parent is recorded separately.
    for row in data["dependencies"]:
        owner = row["linked_from"] if row["kind"] == "library" else row["owner"]
        seen = set()
        while owner != entry:
            require(owner in libraries and owner not in seen, bad)
            seen.add(owner)
            owner = libraries[owner]
    require(data["paths"] == sorted(selected), "scanner paths disagree with dependencies")
    return data["paths"]


def selection(args):
    require(re.fullmatch("[0-9a-f]{64}", args.pin), "supply a trusted lowercase commit ID")
    paths = args.only.copy()
    if args.blender_inputs is not None:
        paths.extend(blender_paths(args.blender_inputs, args.pin))
    require(0 < len(paths) <= 128 and all(map(safe, paths)), "select 1–128 safe exact file paths")
    require(len(paths) == len(set(paths)), "duplicate file selection")
    require(sum(len(p.encode()) for p in paths) <= 65536, "selection exceeds 64 KiB")
    parents = {""}
    for path in paths:
        while "/" in path:
            path = path.rpartition("/")[0]
            parents.add(path)
    require(parents.isdisjoint(paths), "file also selected as a directory")
    require(len(paths) + len(parents) <= 256, "too many ancestors")
    return sorted(paths), parents


def payload(groups):
    gets = size = full = 0
    for total, spans in groups.values():
        covered = requests = 0
        last = -1
        for start, end in sorted(spans):
            requests += start > last
            covered += max(0, end - max(start, last))
            last = max(end, last)
        if 2 * covered >= total:
            gets += 1
            full += 1
            size += total
        else:
            gets += requests
            size += covered
    return {"gets": gets, "get_bytes": size, "full_packs": full, "range_gets": gets - full}


def plan(pin, paths, parents, run):
    groups = {}
    logical = 0
    metadata = {"gets": 0, "get_bytes": 0}
    # An exact-file checkout needs the root and each ancestor's page. A private
    # cache counts shared metadata once without warming the actual extraction.
    with tempfile.TemporaryDirectory() as cache:
        for path in [*sorted(parents), *paths]:
            out, stats = run("stat", "--cache", cache, "--", pin, path)
            for key in metadata:
                metadata[key] += stats[key]
            require(metadata["get_bytes"] <= 64 << 20, "planning metadata exceeds 64 MiB")
            entry = json.loads(out)[path]
            if path in parents:
                require(entry["kind"] == "dir", "invalid ancestor")
                continue
            require(entry["kind"] == "file", "only regular files are eligible")
            logical += entry["size"]
            for _, size, pack, offset, total, _ in entry["chunks"]:
                length, spans = groups.setdefault(pack, (total, set()))
                require(length == total, "inconsistent pack length")
                spans.add((offset, offset + size))
    body = payload(groups)
    cold = {key: metadata[key] + body[key] for key in metadata}
    return {
        "pin": pin,
        "paths": paths,
        "logical_bytes": logical,
        "metadata": metadata,
        "payload": body,
        "cold_total": cold,
        "status": "preview",
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("pin")
    parser.add_argument("--bin", action=Once, help="trusted drift executable (default ./drift)")
    parser.add_argument("--store", action=Once, help="defaults to DRIFT_STORE")
    parser.add_argument("--only", action="append", default=[], metavar="FILE")
    parser.add_argument("--blender-inputs", action=Once, type=Path, metavar="REVIEWED_JSON")
    parser.add_argument(
        "--checkout", action=Once, metavar="NEWDIR", help="requires all three limits"
    )
    for flag in ("--max-logical-bytes", "--max-get-bytes", "--max-gets"):
        parser.add_argument(flag, action=Once, type=int)
    args = parser.parse_args()
    paths, parents = selection(args)
    limits = {
        "logical_bytes": args.max_logical_bytes,
        "gets": args.max_gets,
        "get_bytes": args.max_get_bytes,
    }
    for value in limits.values():
        require(value is None or 0 <= value < 1 << 63, "expected a nonnegative 63-bit limit")
    if args.checkout is not None:
        require(None not in limits.values(), "checkout requires all three limits")
        require(args.checkout and not os.path.lexists(args.checkout), "destination must be absent")
        require(Path(args.checkout).parent.is_dir(), "destination parent must already exist")

    binary = Path(args.bin or "./drift").resolve(strict=True)
    env = os.environ.copy()
    env.pop("DRIFT_CACHE", None)
    env.pop("DRIFT_CACHE_BYTES", None)
    if args.store is not None:
        env["DRIFT_STORE"] = args.store
    require(env.get("DRIFT_STORE"), "supply --store or DRIFT_STORE")

    def run(cmd, *values):
        result = subprocess.run(
            [binary, "--stats", cmd, *values],
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=900 if cmd == "checkout" else 120,
            check=False,
        )
        require(result.returncode == 0, f"drift {cmd} failed, check the store, pin and paths")
        if cmd == "--version":
            require(
                result.stdout.strip() in {
                    b"Astra FS 0.4.0 (drift, storage v1)",
                    b"Astra FS 0.5.0 (drift, storage v1)",
                    b"Astra FS 0.5.1 (drift, storage v1)",
                    b"Astra FS 0.6.0 (drift, storage v1)",
                    b"Astra FS 0.7.0 (drift, storage v1)",
                    b"Astra FS 0.7.1 (drift, storage v1)",
                    b"Astra FS 0.7.2 (drift, storage v1)",
                },
                "expected drift 0.4.0, 0.5.0, 0.5.1, 0.6.0, 0.7.0, 0.7.1 or 0.7.2",
            )
            return
        return result.stdout, json.loads(result.stderr.splitlines()[-1])

    run("--version")
    report = plan(args.pin, paths, parents, run)
    costs = dict(logical_bytes=report["logical_bytes"], **report["cold_total"])
    exceeded = [key for key, limit in limits.items() if limit is not None and costs[key] > limit]
    if exceeded:
        report.update(status="rejected", exceeded=exceeded)
    elif args.checkout is not None:
        flags = [value for path in paths for value in ("--only", path)]
        try:
            out, stats = run("checkout", *flags, "--", args.pin, args.checkout)
            report["actual"] = {key: stats[key] for key in report["cold_total"]}
            report["pin_match"] = out.strip() == args.pin.encode()
            report["status"] = "checked_out"
        except (Invalid, *ERRORS):
            report["status"] = "checkout_failed"
        report["destination_exists"] = os.path.lexists(args.checkout)
        if report["status"] == "checked_out" and (
            report["actual"] != report["cold_total"]
            or not report["pin_match"]
            or not os.path.isdir(args.checkout)
            or os.path.islink(args.checkout)
        ):
            report["status"] = "mismatch"
    print(json.dumps(report, sort_keys=True))
    return {"rejected": 3, "checkout_failed": 1, "mismatch": 4}.get(report["status"], 0)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Invalid as exc:
        sys.exit(str(exc))
    except ERRORS:
        sys.exit("invalid input or failed local operation")
