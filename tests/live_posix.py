"""Opt-in Linux FUSE 3 editing test. All inputs and stores are generated locally."""

import argparse
from contextlib import closing
import ctypes
import errno
import fcntl
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time

BRIDGE = Path(__file__).resolve().parents[1] / "bridges/mount.py"


def require(ok, message):
    if not ok:
        raise RuntimeError(message)


def denied(code, operation, *args):
    try:
        operation(*args)
    except OSError as exc:
        require(exc.errno == code, f"expected errno {code} for {args}, got {exc}")
    else:
        raise RuntimeError(f"expected errno {code} for {args}")


def renameat2(old, new, flags):
    rename = ctypes.CDLL(None, use_errno=True).renameat2
    rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    at_fdcwd = -100
    if rename(at_fdcwd, os.fsencode(old), at_fdcwd, os.fsencode(new), flags) != 0:
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code))


def save(mnt, spool):
    doc, tmp = mnt / "source", mnt / ".save"
    with doc.open("r+b", buffering=0) as old:
        with tmp.open("xb", buffering=0) as draft:
            draft.write(b"revision")
            os.fchmod(draft.fileno(), 0o640)
            os.fsync(draft.fileno())
        denied(errno.EEXIST, renameat2, tmp, doc, 1)
        require(doc.read_bytes() == b"initial", "NOREPLACE overwrote the target")
        tmp.replace(doc)
        require(doc.read_bytes() == b"revision", "editor save lost data")
        require(old.read() == b"initial", "open handle followed replacement")
        os.pwrite(old.fileno(), b"past", 0)
        os.ftruncate(old.fileno(), 4)
        os.fsync(old.fileno())
        require(os.pread(old.fileno(), 40, 0) == b"past", "old handle lost its inode")
        entries = json.loads((spool / "pending.json").read_bytes())["entries"]
        require(not any(p.startswith(".fuse_hidden") for p in entries), "checkpoint leaked inode")
    require(doc.read_bytes() == b"revision", "stale handle changed new file")
    require(doc.stat().st_mode & 0o777 == 0o640, "editor save lost mode")

    transient = mnt / "scratch"
    with transient.open("w+b", buffering=0) as f:
        f.write(b"old")
        transient.unlink()
        transient.write_bytes(b"new")
        os.pwrite(f.fileno(), b"!", 3)
        require(os.pread(f.fileno(), 8, 0) == b"old!", "unlink broke handle")
        require(transient.read_bytes() == b"new", "recreated name aliases old handle")
    transient.unlink()


def edit(mnt):
    log = mnt / "log"
    with log.open("ab", buffering=0) as a, log.open("ab", buffering=0) as b:
        a.write(b"one")
        b.write(b"two")
        a.seek(0)
        a.write(b"three")
        flags = fcntl.fcntl(a, fcntl.F_GETFL)
        fcntl.fcntl(a, fcntl.F_SETFL, flags & ~os.O_APPEND)
        a.seek(0)
        a.write(b"ONE")
        require(log.read_bytes() == b"ONEtwothree", "clearing append did not take effect")
        a.seek(0)
        a.write(b"one")
        fcntl.fcntl(a, fcntl.F_SETFL, flags)
        a.seek(0)
        a.write(b"!")
    require(log.read_bytes() == b"onetwothree!", "append lost data")
    with log.open("r+b", buffering=0) as f:
        log.rename(mnt / "renamed")
        os.ftruncate(f.fileno(), 6)
        os.ftruncate(f.fileno(), 9)
        os.pwrite(f.fileno(), b"!", 9)
        for stamp in ((1 << 30) - 2, (1 << 30) - 1):
            os.utime(f.fileno(), ns=(stamp, stamp))
            require(os.fstat(f.fileno()).st_mtime_ns == stamp, "wrong nanosecond timestamp")
        os.fdatasync(f.fileno())
    require((mnt / "renamed").read_bytes() == b"onetwo\x00\x00\x00!", "incorrect fd truncation")

    left, right = mnt / "current", mnt / "staging"
    for local, version in ((left, b"v1"), (right, b"v2")):
        local.mkdir()
        (local / "version").write_bytes(version)
    with (left / "version").open("rb", buffering=0) as pinned:
        renameat2(left, right, 2)
        require((left / "version").read_bytes() == b"v2", "directory exchange failed")
        require(pinned.read() == (right / "version").read_bytes() == b"v1", "old view changed")
    a, b = left / "version", right / "version"
    renameat2(a, b, 2)
    require(a.read_bytes() == b"v1" and b.read_bytes() == b"v2", "file exchange failed")
    denied(errno.EINVAL, renameat2, a, left, 2)
    denied(errno.ENOENT, renameat2, a, mnt / "missing", 2)
    denied(errno.ENOTEMPTY, right.rmdir)

    tool, link = mnt / "run", mnt / "alias"
    tool.write_bytes(b"#!/bin/sh\nprintf 'ready\\n'\n")
    tool.chmod(0o644)
    denied(errno.EACCES, subprocess.check_output, [tool])
    tool.chmod(0o755)
    link.symlink_to("run")
    require(subprocess.check_output([link], timeout=5) == b"ready\n", "execute via symlink failed")
    denied(errno.EINVAL, (mnt / "absolute").symlink_to, "/etc/passwd")
    denied(errno.EINVAL, (mnt / "parent").symlink_to, "../outside")
    denied(errno.EACCES, (mnt / "locked").write_bytes, b"denied")
    denied(errno.EILSEQ, os.mkdir, os.fsencode(mnt) + b"/invalid-\xff")
    dh = os.open(mnt, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(dh)
    finally:
        os.close(dh)


def tools(work, home, *, create):
    # No inherited Git repository, credentials, configuration or hooks.
    env = dict(
        PATH=os.environ["PATH"], HOME=str(home), GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT="0",
        GIT_AUTHOR_NAME="Fixture", GIT_AUTHOR_EMAIL="fixture@example.invalid",
        GIT_COMMITTER_NAME="Fixture", GIT_COMMITTER_EMAIL="fixture@example.invalid",
    )

    def run(*args):
        return subprocess.check_output(args, cwd=work, env=env, timeout=15)

    if create:
        work.mkdir()
        run("git", "init", "-q", "--template=", "-b", "main")
        (work / "module").write_bytes(b"first\n")
        run("git", "add", "module")
        run("git", "commit", "-qm", "initial")
        run("git", "switch", "-qc", "agent")
        run("sed", "-i", "s/first/second/", "module")
        run("git", "commit", "-qam", "edit")
        run("git", "switch", "-q", "main")
    run("git", "fsck", "--no-progress")
    require(run("git", "show", "agent:module") == b"second\n", "Git lost edit")
    require((work / "module").read_bytes() == b"first\n", "Git checkout changed")
    for mode in ("delete", "wal"):
        with closing(sqlite3.connect(work / f"{mode}.db", timeout=5)) as db:
            if create:
                actual = db.execute(f"PRAGMA journal_mode={mode}").fetchone()
                require(actual == (mode,), f"SQLite did not use {mode} journaling")
                db.execute("CREATE TABLE events(version INTEGER)")
                for i in range(3):
                    db.execute("INSERT INTO events VALUES(?)", (i,))
                    db.commit()
            require(db.execute("PRAGMA integrity_check").fetchone() == ("ok",), "bad database")
            rows = db.execute("SELECT version FROM events ORDER BY version").fetchall()
            require(rows == [(0,), (1,), (2,)], "lost SQLite commit")


def exercise(binary, legacy_reader=False):
    if os.geteuid() == 0:
        raise SystemExit("Use an unprivileged user to exercise permission checks")
    binary = Path(binary).resolve(strict=True)
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        src, store, mnt, spool = (root / p for p in ("src", "store", "mnt", "spool"))
        mnt.mkdir()
        src.mkdir()
        (src / "source").write_bytes(b"initial")
        (src / "locked").write_bytes(b"unchanged")
        (src / "locked").chmod(0o444)
        env = dict(os.environ, DRIFT_STORE=str(store), FUSE_LIBRARY_NAME="fuse3")
        env.pop("DRIFT_CACHE", None)

        def cli(*args):
            return subprocess.check_output([binary, *args], env=env, timeout=20)

        base = cli("push", src).strip()
        cmd = [sys.executable, BRIDGE, "--bin", binary, "--store", store, "mount", "main",
               mnt, "--spool", spool]
        if legacy_reader:
            cmd.append("--legacy-reader")
        proc = subprocess.Popen(cmd, env=env)
        try:
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline and proc.poll() is None and not os.path.ismount(mnt):
                time.sleep(0.05)
            require(os.path.ismount(mnt), "FUSE mount did not start")
            save(mnt, spool)
            edit(mnt)
            tools(mnt / "workspace", root, create=True)
            require(cli("head", "main").strip() == base, "early publication")
            subprocess.run(["fusermount3", "-u", mnt], timeout=10, check=True)
            require(proc.wait(timeout=30) == 0, "clean publication failed")
        finally:
            if os.path.ismount(mnt):
                subprocess.run(["fusermount3", "-uz", mnt], check=False, timeout=10)
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=10)
        require(not spool.exists(), "published spool left behind")
        after = root / "checkout"
        cli("verify", "main")
        cli("checkout", "main", after)
        require({p.name for p in after.iterdir()} == {
            "source", "locked", "renamed", "current", "staging", "run", "alias", "workspace"
        }, "unexpected published namespace")
        require((after / "source").read_bytes() == b"revision", "published wrong revision")
        require((after / "locked").read_bytes() == b"unchanged", "permission check failed")
        require((after / "renamed").read_bytes() == b"onetwo\x00\x00\x00!", "published wrong data")
        require((after / "renamed").stat().st_mtime_ns == (1 << 30) - 1, "published wrong mtime")
        require((after / "current/version").read_bytes() == b"v1", "published wrong directory")
        require((after / "staging/version").read_bytes() == b"v2", "published wrong exchange")
        require(subprocess.check_output([after / "alias"], timeout=5) == b"ready\n", "lost mode")
        require(cli("cat", base, "source") == b"initial", "mutated original")
        tools(after / "workspace", root, create=False)
        print("FUSE saves, handles, renameat2, append, modes, symlinks, Git and SQLite passed.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary")
    parser.add_argument("--legacy-reader", action="store_true")
    args = parser.parse_args()
    exercise(args.binary, args.legacy_reader)
