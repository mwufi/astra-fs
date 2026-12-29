"""Bounded, local-only Git LFS vs pinned native checkout benchmark."""

import argparse
from collections import Counter
from hashlib import sha256, shake_256
import json
import os
from pathlib import Path
import platform
import shlex
import shutil
from statistics import median
import subprocess
import sys
import tempfile
from time import perf_counter


ADAPTER = Path(__file__).resolve().parents[2] / "scripts/astra-lfs"
SIZE = 32 * 1024
FILES = {f"shots/take-{i:02}.bin": shake_256(f"astra-lfs-v1-{i}".encode()).digest(SIZE)
         for i in range(32)}
ALL = list(FILES)
THREE = [ALL[i] for i in (0, 15, 31)]


def check(ok, message):
    if not ok:
        raise RuntimeError(message)


def object_path(name):
    oid = sha256(FILES[name]).hexdigest()
    return f"lfs/{oid[:2]}/{oid[2:4]}/{oid}"


def pull(names):
    return ["pull", *([] if names == ALL else ["--include=" + ",".join(names)]), "origin"]


def check_peer(repo, selected):
    for name, data in FILES.items():
        path = object_path(name)
        pointer = ("version https://git-lfs.github.com/spec/v1\n"
                   f"oid sha256:{Path(path).name}\nsize {SIZE}\n").encode()
        cache = repo / ".git/lfs/objects" / path[4:]
        check(cache.exists() == (name in selected), "unexpected LFS cache selection")
        if name in selected:
            check(cache.read_bytes() == data, "wrong cached object")
        check((repo / name).read_bytes() == (data if name in selected else pointer),
              "wrong working file or noncanonical pointer")


def counters(result):
    # A partial checkout also prints a warning before the counters.
    return json.loads(result.stderr.splitlines()[-1])


def bench(root, drift, runs):
    store, packed, origin = root / "objects", root / "packed", root / "origin.git"
    home, tools, empty = root / "home", root / "tools", root / "empty"
    for directory in (home, tools, empty):
        directory.mkdir()
    git, lfs = shutil.which("git"), shutil.which("git-lfs")
    check(git and lfs and os.access(drift, os.X_OK), "need git, git-lfs and executable drift")
    (tools / "git-lfs").symlink_to(Path(lfs).absolute())
    (tools / "python3").symlink_to(sys.executable)
    env = dict(HOME=str(home), TMPDIR=str(root), PATH=f"{tools}:/usr/bin:/bin",
               GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_ATTR_NOSYSTEM="1",
               GIT_ALLOW_PROTOCOL="file", GIT_TERMINAL_PROMPT="0", GIT_TEMPLATE_DIR=str(empty),
               GIT_CEILING_DIRECTORIES=str(root), GIT_AUTHOR_NAME="Fixture",
               GIT_AUTHOR_EMAIL="fixture@example.invalid", GIT_COMMITTER_NAME="Fixture",
               GIT_COMMITTER_EMAIL="fixture@example.invalid", DRIFT_BIN=str(drift),
               ASTRA_LFS_STORE=str(store))
    git_cmd = [git, "-c", f"core.hooksPath={os.devnull}", "-c", "filter.lfs.process=git-lfs filter-process",
               "-c", "filter.lfs.clean=git-lfs clean -- %f", "-c", "filter.lfs.smudge=git-lfs smudge -- %f",
               "-c", "filter.lfs.required=true", "-c", "lfs.standalonetransferagent=astra",
               "-c", f"lfs.customtransfer.astra.path={ADAPTER}",
               "-c", "lfs.customtransfer.astra.concurrent=false"]

    def run(*args, cwd=root, **extra):
        return subprocess.run(args, cwd=cwd, env=env | extra, stdin=subprocess.DEVNULL,
                              capture_output=True, check=True, timeout=90)

    # Only untimed passes use this exec shim. Log command names and native counters.
    shim, trace = tools / "count", root / "trace"
    log = shlex.quote(str(trace))
    shim.write_text(f'#!/bin/sh\necho "cmd $3" >> {log}\nexec {shlex.quote(str(drift))} --stats "$@" 2>> {log}\n')
    shim.chmod(0o700)

    def traced(repo, *args):
        trace.write_text("")
        run(*git_cmd, "lfs", *args, cwd=repo, DRIFT_BIN=str(shim))
        lines = trace.read_text().splitlines()
        commands = Counter(line[4:] for line in lines if line.startswith("cmd "))
        stats = [json.loads(line) for line in lines if line.startswith("{")]
        return commands, Counter({k: sum(row[k] for row in stats) for k in
                                  ("gets", "get_bytes", "puts", "cache_hits")})

    def head():
        return run(drift, "--store", store, "head", "main").stdout.strip().decode()

    def inventory():
        return {p.relative_to(store): sha256(p.read_bytes()).digest()
                for p in store.rglob("*") if p.is_file()}

    writer, source = root / "writer", root / "source"
    run(*git_cmd, "init", "-q", "--bare", "-b", "main", origin)
    run(*git_cmd, "init", "-q", "-b", "main", writer)
    run(*git_cmd, "remote", "add", "origin", origin, cwd=writer)
    (writer / ".gitattributes").write_text("*.bin filter=lfs diff=lfs merge=lfs -text\n")
    for tree in (writer, source):
        (tree / "shots").mkdir(parents=True)
        for name, data in FILES.items():
            (tree / name).write_bytes(data)
    run(*git_cmd, "add", ".gitattributes", "shots", cwd=writer)
    run(*git_cmd, "commit", "-qm", "32 synthetic shots", cwd=writer)
    for path in [*source.rglob("*"), source]:
        os.utime(path, (1_700_000_000, 1_700_000_000))
    seed = root / "seed"
    seed.mkdir()
    run(drift, "--store", store, "push", seed)
    push = ("push", "--all", "origin")
    initial, _ = traced(writer, *push)
    run(*git_cmd, "push", "-q", "origin", "HEAD", cwd=writer)
    pin, before = head(), inventory()
    retry, _ = traced(writer, *push)
    check(initial["lfs-put"] == retry["lfs-put"] == len(ALL), "push did not offer all objects")
    check(head() == pin and before == inventory(), "repeated push changed the store")
    check(not any((origin / "lfs/objects").rglob("*")), "bare remote received LFS data")
    packed_pin = run(drift, "--store", packed, "push", source).stdout.strip().decode()

    def layout(repo, revision, by_oid):
        result = run(drift, "--store", repo, "--stats", "index", revision)
        rows = json.loads(result.stdout)
        files = {name: row["chunks"] for name, row in rows.items() if row["kind"] == "file"}
        check(len(files) == len(ALL), "unexpected files in snapshot")
        packs = set()
        for i, name in enumerate(ALL):
            chunks = files[object_path(name) if by_oid else name]
            check(len(chunks) == 1, "expected a single chunk")
            oid, size, pack, offset, total, _ = chunks[0]
            check(oid == sha256(FILES[name]).hexdigest() and size == SIZE, "wrong chunk")
            check((offset, total) == ((0, SIZE) if by_oid else (i * SIZE, len(ALL) * SIZE)),
                  "unexpected pack offsets")
            packs.add(pack)
        check(len(packs) == (len(ALL) if by_oid else 1), "unexpected pack layout")
        return counters(result)

    metadata = {"oid": layout(store, pin, True), "packed": layout(packed, packed_pin, False)}
    report = dict(metadata=metadata, files=len(ALL), bytes_each=SIZE, selected=THREE, runs=runs,
                  git=run(git, "--version").stdout.decode().strip(),
                  lfs=run(lfs, "version").stdout.decode().strip(),
                  platform=platform.system() + " " + platform.machine(), python=platform.python_version(),
                  push=initial, retry=retry, retry_unchanged=True, transfers={})

    def clone(path):
        run(*git_cmd, "clone", "-q", "--no-local", origin, path, GIT_LFS_SKIP_SMUDGE="1")
        check_peer(path, [])

    def direct(path, names, by_oid, measure):
        repo, revision = (store, pin) if by_oid else (packed, packed_pin)
        outputs = {object_path(n) if by_oid else n: FILES[n] for n in names}
        args = [drift, "--store", repo]
        if not measure:
            args.append("--stats")
        args.extend(["checkout", revision, path])
        if names != ALL:
            for name in outputs:
                args.extend(["--only", name])
        start = perf_counter()
        result = run(*args)
        elapsed = perf_counter() - start
        actual = {p.relative_to(path).as_posix(): p.read_bytes() for p in path.rglob("*") if p.is_file()}
        check(actual == outputs, "native checkout differs")
        if measure:
            return elapsed
        stats = counters(result)
        meta = metadata["oid" if by_oid else "packed"]
        payload = len(names) * SIZE
        # One full pack per OID. Packed selection touches three disjoint spans or one full pack.
        reads = len(names) if by_oid or names != ALL else 1
        check(stats["gets"] == meta["gets"] + reads and stats["get_bytes"] == meta["get_bytes"] + payload
              and not stats["puts"] and not stats["cache_hits"], "unexpected checkout cost")
        return dict(stats, pack_reads=reads, inferred_pack_ranges=reads if not by_oid and names != ALL else 0)

    for names in (THREE, ALL):
        key = str(len(names))
        peer = root / f"trace-{key}"
        clone(peer)
        checkout, _ = traced(peer, "checkout")
        check(not checkout, "checkout unexpectedly invoked drift")
        check_peer(peer, [])
        commands, stats = traced(peer, *pull(names))
        check_peer(peer, names)
        check(commands == {"head": len(names), "cat": len(names)}, "unexpected adapter commands")
        # cat reads a pinned commit and one page, then one range per single-chunk object.
        check(stats["gets"] == 4 * len(names) and not stats["cache_hits"] and not stats["puts"]
              and stats["get_bytes"] == len(names) * (64 + metadata["oid"]["get_bytes"] + SIZE),
              "unexpected native read pattern")
        warm, _ = traced(peer, *pull(names))
        check(not warm, "repeat pull fetched an already cached asset")
        check_peer(peer, names)
        report["transfers"][key] = dict(
            native=commands, stats=stats, inferred_pack_ranges=len(names),
            pointer_only_checkout=checkout, warm_pull=warm,
            oid_checkout=direct(root / f"oid-{key}", names, True, False),
            packed_checkout=direct(root / f"packed-{key}", names, False, False),
            ms={kind: [] for kind in ("pull", "oid_checkout", "packed_checkout")})

    for trial in range(runs):
        for names in ((THREE, ALL) if trial % 2 == 0 else (ALL, THREE)):
            timing = report["transfers"][str(len(names))]["ms"]
            with tempfile.TemporaryDirectory(dir=root) as trial_dir:
                dest = Path(trial_dir)
                peer = dest / "peer"
                clone(peer)
                cmd = pull(names)
                start = perf_counter()
                run(*git_cmd, "lfs", *cmd, cwd=peer)
                timing["pull"].append(round(1000 * (perf_counter() - start), 2))
                check_peer(peer, names)
                for kind in ("oid_checkout", "packed_checkout"):
                    elapsed = direct(dest / kind, names, kind == "oid_checkout", True)
                    timing[kind].append(round(1000 * elapsed, 2))
    for row in report["transfers"].values():
        row["median_ms"] = {kind: median(values) for kind, values in row["ms"].items()}
    check(before == inventory(), "downloads changed the LFS store")
    return report


if __name__ == "__main__":
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bin", type=Path, default=os.getenv("DRIFT_BIN", "./drift"))
    parser.add_argument("--runs", type=int, choices=range(1, 6), default=3)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="astra-lfs-bench-") as work:
        print(json.dumps(bench(Path(work).resolve(), args.bin.resolve(strict=True), args.runs), indent=2))
