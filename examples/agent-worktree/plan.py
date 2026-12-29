"""Compare a pinned local Git cone with a pinned local Astra snapshot, without checkout."""

import argparse
import json
import os
import re
import resource
import shutil
import signal
import subprocess
import sys
import tempfile
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
import checkout_plan as costs

require = costs.require
UNSUPPORTED = {"120000": "symlink", "160000": "submodule"}
MAX_REPORT = 64 << 20


def limit_report():
    # A tiny tree pack can expand into a huge recursive listing. Bound writes in
    # the child and reserve one byte to detect overflow even on a short write.
    soft, hard = resource.getrlimit(resource.RLIMIT_FSIZE)
    if soft == resource.RLIM_INFINITY or soft > MAX_REPORT + 1:
        resource.setrlimit(resource.RLIMIT_FSIZE, (MAX_REPORT + 1, hard))
    signal.signal(signal.SIGXFSZ, signal.SIG_IGN)


def safe(path):
    return costs.safe(path) and ".git" not in path.casefold().split("/") and not path.startswith('"')


def git_selection(args, temp, run):
    repo = args.git_dir.resolve(strict=True)
    index = args.index or repo / "index"
    require(repo.is_dir() and index.is_file(), "expected a local Git directory and index")
    work, private = temp / "empty", temp / "review.git"
    work.mkdir()
    base = ["git", "-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null",
            "-c", "maintenance.auto=false", "-c", "gc.auto=0"]

    def git(*cmd, data=b"", source=False):
        extra = {"GIT_INDEX_FILE": str(temp / "unused")} if source else {}
        return run([*base, "--git-dir", repo if source else private, "--work-tree", work,
                    "-c", "core.ignoreCase=false", *cmd], f"git {cmd[0]} failed", data, **extra)[0]

    commit = git("rev-parse", "--verify", args.git_pin + "^{commit}", source=True)
    require(commit.strip().decode() == args.git_pin, "expected a full Git commit ID")
    algo = "sha1" if len(args.git_pin) == 40 else "sha256"
    run([*base, "init", "--quiet", "--bare", "--template=", "--object-format=" + algo, private],
        "cannot initialize private Git metadata")
    # Git can refresh shared-index timestamps and tree objects when it expands a
    # sparse index. Give it private copies of the indexes and just the pinned trees.
    trees = git("pack-objects", "--stdout", "--revs", "--filter=blob:none", "--threads=1",
                data=(args.git_pin + "^{tree}\n").encode(), source=True)
    git("index-pack", "--stdin", data=trees)
    total = 0
    for src in [index, *repo.glob("sharedindex.*")]:
        total += src.stat().st_size
        require(src.is_file() and total <= 64 << 20, "expected at most 64 MiB of Git indexes")
        shutil.copyfile(src, private / ("index" if src == index else src.name))

    # Compare modes, object IDs and names. Skip-worktree flags describe the old cone.
    tree = git("ls-tree", "-rz", "--full-tree", args.git_pin, source=True)
    staged = git("ls-files", "--stage", "-z")
    require(tree.count(b"\0") == staged.count(b"\0"), "Git index differs from pin")
    modes = {}
    for item, entry in zip(tree.split(b"\0")[:-1], staged.split(b"\0")[:-1]):
        meta, path = item.split(b"\t", 1)
        mode, _, oid = meta.split()
        require(entry == mode + b" " + oid + b" 0\t" + path, "Git index differs from pin")
        modes[path.decode()] = mode.decode()
    require(all(any(p.startswith(d + "/") for p in modes) for d in args.include),
            "each inclusion must be a tracked Git directory")
    rules = temp / "rules"
    rules.write_text("\n".join(args.include) + "\n", encoding="utf-8")
    names = b"".join(p.encode() + b"\0" for p in modes)
    chosen = git("sparse-checkout", "check-rules", "--cone", "--rules-file", rules, "-z", data=names)
    return {p: modes[p] for p in chosen.decode().split("\0")[:-1]}


def plan(args, temp):
    binary = args.bin.resolve(strict=True)
    require("://" not in args.store and Path(args.store).is_dir(), "supply an existing local store")
    store = Path(args.store).resolve()
    env = dict(PATH=os.defpath, HOME=str(temp), TMPDIR=str(temp), GIT_CONFIG_NOSYSTEM="1",
               GIT_CONFIG_GLOBAL=os.devnull, GIT_NO_REPLACE_OBJECTS="1", GIT_OPTIONAL_LOCKS="0",
               GIT_NO_LAZY_FETCH="1", GIT_ALLOW_PROTOCOL="", GIT_TERMINAL_PROMPT="0")

    def run(cmd, message, data=b"", **extra):
        with tempfile.TemporaryFile(dir=temp) as out:
            p = subprocess.run(cmd, cwd=temp, env=dict(env, **extra), input=data,
                               stdout=out, stderr=subprocess.PIPE, timeout=120, preexec_fn=limit_report)
            require(os.fstat(out.fileno()).st_size <= MAX_REPORT, "metadata report exceeds 64 MiB")
            require(p.returncode == 0, message)
            out.seek(0)
            return out.read(), p.stderr

    def drift(op, *flags):
        out, err = run([binary, "--store", store, "--stats", op, *flags, "--", args.pin],
                       f"drift {op} failed")
        stats = json.loads(err.splitlines()[-1])
        return out, {k: stats[k] for k in ("gets", "get_bytes")}

    chosen = git_selection(args, temp, run)
    skipped = {p: UNSUPPORTED[m] for p, m in chosen.items() if m in UNSUPPORTED}
    paths = sorted(chosen.keys() - skipped.keys())
    require(paths, "no regular files after skipping Git symlinks and submodules")
    require(all(safe(p) and chosen[p] in ("100644", "100755") for p in paths),
            "expected safe regular Git files")
    require(set(args.require_root).issubset(paths), "missing required Git root file")
    require(sum(8 + len(p.encode()) for p in paths) <= 128 << 10, "narrow the file selection")

    # A lookup per Git file could miss extra Astra files in a package or its ancestors.
    version, _ = run([binary, "--version"], "drift version failed")
    require(version.strip() in (
        b"Astra FS 0.7.1 (drift, storage v1)",
        b"Astra FS 0.7.2 (drift, storage v1)",
    ), "expected drift 0.7.1 or 0.7.2")
    raw, scan = drift("index")
    rows = json.loads(raw, object_pairs_hook=costs.unique)
    parents = {d.as_posix() for path in args.include for d in Path(path).parents}
    cones = tuple(d + "/" for d in args.include)
    omitted = tuple(p + "/" for p, reason in skipped.items() if reason == "submodule")
    selected = set()
    for p, row in rows.items():
        if p in skipped:
            expected = "link" if skipped[p] == "symlink" else "dir"
            require(row["kind"] == expected, "Astra and Git cone file types disagree")
            continue
        if row["kind"] == "dir" or p.startswith(omitted):
            continue
        if (p.rpartition("/")[0] or ".") in parents or p.startswith(cones):
            require(row["kind"] == "file", "unsupported Astra link in selection")
            selected.add(p)
    require(selected == set(paths), "Astra and Git cone file sets disagree")

    groups = {}
    logical = 0
    for path in paths:
        logical += rows[path]["size"]
        for _, size, pack, offset, total, _ in rows[path]["chunks"]:
            length, spans = groups.setdefault(pack, (total, set()))
            require(length == total, "inconsistent pack length")
            spans.add((offset, offset + size))
    payload = costs.payload(groups)
    flags = [arg for path in paths for arg in ("--only", path)]
    pin, metadata = drift("prefetch", "--metadata", "--cache", temp / "metadata", *flags)
    require(pin.strip() == args.pin.encode(), "unexpected Astra pin")
    cold = {key: metadata[key] + payload[key] for key in metadata}
    planning = {key: metadata[key] + scan[key] for key in metadata}
    limits = dict(logical_bytes=args.max_logical_bytes, get_bytes=args.max_get_bytes, gets=args.max_gets)
    exceeded = [k for k, v in dict(logical_bytes=logical, **cold).items() if v > limits[k]]
    return dict(status="rejected" if exceeded else "partial" if skipped else "preview",
                pin=args.pin, git_pin=args.git_pin, include=args.include, paths=paths, skipped=skipped,
                logical_bytes=logical, metadata=metadata, payload=payload, cold_total=cold,
                planning=planning, limits=limits, exceeded=exceeded)


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--bin", type=Path, action=costs.Once)
    parser.add_argument("--index", type=Path, action=costs.Once, help="defaults to GIT_DIR/index")
    parser.add_argument("--git-dir", type=Path, action=costs.Once, required=True)
    for name in ("--git-pin", "--store", "--pin"):
        parser.add_argument(name, action=costs.Once, required=True)
    parser.add_argument("--include", metavar="DIR", action="append", required=True)
    parser.add_argument("--require-root", metavar="FILE", action="append", default=[])
    for name in ("--max-logical-bytes", "--max-get-bytes", "--max-gets"):
        parser.add_argument(name, action=costs.Once, type=int, required=True)
    args = parser.parse_args()
    args.bin = args.bin or Path("./drift")
    require(re.fullmatch("[0-9a-f]{64}", args.pin), "expected a full Astra commit ID")
    require(re.fullmatch("[0-9a-f]{40}([0-9a-f]{24})?", args.git_pin), "expected a full Git commit ID")
    require(len(args.include) <= 128 and all(map(safe, args.include)), "expected 1–128 safe directories")
    require(all(safe(p) and "/" not in p for p in args.require_root), "expected root file names")
    require(all(0 <= n < 1 << 63 for n in (args.max_logical_bytes, args.max_get_bytes, args.max_gets)),
            "expected nonnegative 63-bit limits")
    os.umask(0o077)
    with tempfile.TemporaryDirectory() as folder:
        report = plan(args, Path(folder).resolve())
    print(json.dumps(report, sort_keys=True))
    return {"rejected": 3, "partial": 4}.get(report["status"], 0)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except costs.Invalid as exc:
        sys.exit(str(exc))
    except costs.ERRORS:
        sys.exit("invalid input or failed local operation")
