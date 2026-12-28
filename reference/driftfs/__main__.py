"""Command line client. IDs on stdout, statistics and diagnostics on stderr."""

import argparse
import json
import os
import re
import sys
from pathlib import Path

from .repo import Repo, differences
from .store import Conflict


def parser():
    p = argparse.ArgumentParser(prog="drift", description="Packed workspaces on object storage")
    p.add_argument(
        "--store",
        default=os.getenv("DRIFT_STORE"),
        help="directory or s3://bucket/prefix (DRIFT_STORE)",
    )
    p.add_argument(
        "--cache",
        default=os.getenv("DRIFT_CACHE", "~/.cache/driftfs"),
        help="private disk cache parent (DRIFT_CACHE)",
    )
    p.add_argument("--cache-mib", type=int, default=1024, help="soft disk budget, 0 for RAM only")
    p.add_argument("--workers", type=int, default=8)
    p.add_argument(
        "--stats", action="store_true", help="print logical object I/O as JSON on stderr"
    )
    cmds = p.add_subparsers(dest="command", required=True)

    def cmd(name, help_text, *args):
        q = cmds.add_parser(name, help=help_text)
        for a in args:
            q.add_argument(a)
        return q

    q = cmd("push", "capture a complete directory. Existing branches require --base", "directory")
    q.add_argument("-b", "--branch", default="main")
    q.add_argument("--base", help="full commit ID originally checked out")
    q.add_argument("-m", "--message", default="snapshot")
    q = cmd("replace", "publish one existing file from a local path", "path", "local")
    q.add_argument("-b", "--branch", default="main")
    q.add_argument("--base", required=True, help="expected destination head ID")
    cmd("head", "print current commit ID", "branch")
    cmd("fork", "create a branch from a revision, without copying file data", "revision", "new")
    for op, description in (
        ("merge", "three-way merge a revision into a branch"),
        ("revert", "restore a revision as a new commit on a branch"),
    ):
        q = cmd(op, description, "revision")
        q.add_argument("-b", "--branch", default="main")
        q.add_argument("--base", required=True, help="expected destination head ID")
    q = cmd("checkout", "write a revision to a new directory", "revision", "directory")
    q.add_argument(
        "--only", action="append", help="extract a subset. Never push this as a complete tree"
    )
    q = cmd("cat", "stream a file or byte range to stdout", "revision", "path")
    q.add_argument("--offset", type=int, default=0)
    q.add_argument("--length", type=int)
    q = cmd("ls", "list paths as JSON strings without reading file data", "revision")
    q.add_argument("--under", help="restrict to one subtree")
    cmd("stat", "print a file manifest including physical chunk locators", "revision", "path")
    cmd("diff", "compare logical contents and modes", "before", "after")
    q = cmd("log", "print first-parent history as JSON lines", "revision")
    q.add_argument("-n", type=int, default=20)
    q = cmd("prefetch", "warm a private cache", "revision")
    q.add_argument("--only", action="append", help="fetch packs touching this subtree")
    q.add_argument("--metadata", action="store_true", help="cache only metadata")
    cmd("verify", "read and verify a revision from the origin, bypassing disk cache", "revision")
    q = cmd(
        "mount",
        "Linux foreground mount, read-only unless --spool is given",
        "revision",
        "mountpoint",
    )
    q.add_argument(
        "--spool", help="new private directory for writes. Publish once on clean unmount"
    )
    cmd("recover", "retry a pending unmount on a branch at the original base", "spool", "branch")
    return p


def recover(repo, spool, branch):
    path = Path(spool).resolve(strict=True)
    if path.stat().st_uid != os.geteuid() or path.stat().st_mode & 0o077:
        raise ValueError("expected a private spool owned by this user")
    pending = json.loads((path / "pending.json").read_bytes())
    dirty = {}
    for name, fname in pending["dirty"].items():
        if not re.fullmatch("inode-[1-9][0-9]*", fname):
            raise ValueError("invalid dirty inode")
        dirty[name] = path / fname
    return repo.publish(branch, pending["base"], pending["entries"], dirty, "recovered workspace")


def run(repo, a):
    op = a.command
    if op == "push":
        print(repo.push(a.branch, a.directory, a.base, a.message).id)
    elif op == "replace":
        print(repo.replace(a.branch, a.path, a.local, a.base).id)
    elif op == "head":
        print(repo.head(a.branch)[0])
    elif op == "fork":
        print(repo.fork(a.revision, a.new))
    elif op in ("merge", "revert"):
        fn = repo.merge if op == "merge" else repo.revert
        print(fn(a.branch, a.revision, a.base).id)
    elif op == "diff":
        changes = differences(repo.snapshot(a.before).entries, repo.snapshot(a.after).entries)
        for change, name in changes:
            print(change, json.dumps(name))
    elif op == "recover":
        print(recover(repo, a.spool, a.branch).id)
    else:
        snap = repo.snapshot(a.revision)
        if op == "checkout":
            snap.checkout(a.directory, a.only)
            if a.only:
                print(
                    "Partial checkout. Use replace for edits. A full push deletes omitted paths.",
                    file=sys.stderr,
                )
            print(snap.id)
        elif op == "ls":
            for path, e in snap.select([a.under] if a.under else None).items():
                print(e["kind"], e.get("size", "-"), json.dumps(path))
        elif op == "stat":
            print(json.dumps(snap.entry(a.path), indent=2))
        elif op == "cat":
            for buf in snap.stream(a.path, a.offset, a.length):
                sys.stdout.buffer.write(buf)
        elif op == "prefetch":
            rows = snap.select(a.only)
            n = 0 if a.metadata else snap.prefetch(a.only)
            print(json.dumps(dict(entries=len(rows), pack_bytes=n)))
        elif op == "verify":
            print(json.dumps(dict(verified=snap.id, pack_bytes=snap.verify())))
        elif op == "log":
            for i in range(a.n):
                print(
                    json.dumps(
                        {
                            "id": snap.id,
                            **{k: snap.commit[k] for k in ("time_ns", "parents", "message")},
                        }
                    )
                )
                if not snap.commit["parents"] or i + 1 == a.n:
                    break
                snap = repo.snapshot(snap.commit["parents"][0])
        elif op == "mount":
            from .mount import mount

            if a.spool and a.revision == snap.id:
                raise ValueError("a writable mount needs a branch")
            destination = Path(a.mountpoint).resolve(strict=True)
            for private in (getattr(repo.io.store, "root", None), repo.cache.root):
                if private and (
                    private.is_relative_to(destination) or destination.is_relative_to(private)
                ):
                    raise ValueError("mount outside the local store and cache")

            def publish(entries, dirty):
                print(repo.publish(a.revision, snap.id, entries, dirty).id)

            print("pinned " + snap.id, file=sys.stderr, flush=True)
            mount(snap, a.mountpoint, a.spool, publish if a.spool else None)


def main():
    p = parser()
    a = p.parse_args()
    if not a.store:
        p.error("set DRIFT_STORE or supply --store")
    if a.cache_mib < 0:
        p.error("--cache-mib must be nonnegative")
    try:
        repo = Repo(
            a.store,
            None if a.command == "verify" else a.cache,
            a.workers,
            disk_bytes=a.cache_mib << 20,
        )
        try:
            run(repo, a)
        finally:
            if a.stats:
                print(json.dumps(repo.io.counts, sort_keys=True), file=sys.stderr)
    except Conflict as exc:
        print("drift conflict:", exc, file=sys.stderr)
        return 3
    except Exception as exc:
        print(f"drift: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
