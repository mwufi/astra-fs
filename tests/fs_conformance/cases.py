"""Small application traces and a deterministic native-filesystem differential."""

from __future__ import annotations

import errno
import os
import random
import unicodedata
from collections import Counter

from backends import Drive, check

PAGE = 128 << 10  # mac/Drive/journal.py
LIMIT = 4 * PAGE


class Gap(Exception):
    """An observed, specifically identified difference on the direct drive."""


def snapshot(fs, folder=""):
    result = {}
    for name, directory, mode, size in fs.entries(folder):
        path = f"{folder}/{name}" if folder else name
        check(path not in result, f"duplicate entry {path!r}")
        if directory:
            result[path] = (mode, None)
            result.update(snapshot(fs, path))
        else:
            check(0 <= size <= LIMIT, f"{path!r} has unexpected size {size}")
            with fs.handle(path) as handle:
                data = fs.read(handle, size + 1, 0)
                check(len(data) == size, f"{path!r} claims {size} bytes, read {len(data)}")
                check(fs.read(handle, 1, size) == b"", f"{path!r} returned data at EOF")
            result[path] = (mode, data)
    return result


def compare(expected, actual):
    check(expected.keys() == actual.keys(), f"different names {sorted(expected.keys() ^ actual.keys())}")
    for path, (mode, data) in expected.items():
        other_mode, other = actual[path]
        check(mode == other_mode, f"{path!r} expected mode {mode:o}, got {other_mode:o}")
        check((data is None) == (other is None), f"{path!r} changed type")
        if data != other:
            first = next((i for i, (a, b) in enumerate(zip(data, other)) if a != b),
                         min(len(data), len(other)))
            raise AssertionError(
                f"{path!r} differs at byte {first}, expected {len(data)} bytes, got {len(other)}"
            )


def put(fs, path, data):
    fs.create(path)
    with fs.handle(path) as handle:
        check(fs.write(handle, data, 0) == len(data), f"short create {path!r}")


def edit(fs, op, path, *args):
    if op == "put":
        put(fs, path, *args)
    elif op == "append":
        check(fs.append(path, *args) == len(args[0]), f"short append {path!r}")
    elif op in ("write", "truncate", "fsync", "read"):
        with fs.handle(path) as handle:
            value = getattr(fs, op)(handle, *args)
            if op == "write":
                check(value == len(args[0]), f"short write {path!r}")
            elif op == "read":
                return value
    else:
        getattr(fs, op)(path, *args)


def label(op, *args):
    values = [f"<{len(a)} bytes>" if isinstance(a, bytes) else repr(a) for a in args]
    return f"{op}({', '.join(values)})"


class Trial:
    def __init__(self, oracle, target):
        self.oracle = oracle
        self.target = target
        self.counts = Counter()
        self.step = "setup"
        self.tree = {}
        self.verify()

    def verify(self):
        self.tree = snapshot(self.oracle)
        compare(self.tree, snapshot(self.target))

    def do(self, op, *args, error=None):
        if op in ("reopen", "publish") and not isinstance(self.target, Drive):
            op = "rescan"
        self.counts[op] += 1
        self.step = f"step {sum(self.counts.values())} {label(op, *args)}"
        if op in ("reopen", "publish"):
            self.target.restart(publish=op == "publish")
        elif op != "rescan":
            results = []
            for fs in (self.oracle, self.target):
                try:
                    result = edit(fs, op, *args)
                except OSError as exc:
                    if error is None or exc.errno != error:
                        raise
                    result = exc.errno
                else:
                    check(error is None, f"expected {errno.errorcode.get(error)}")
                results.append(result)
            check(results[0] == results[1], "different read results")
        self.verify()


def rename(t):
    t.do("mkdir", "work")
    t.do("put", "work/doc", b"original")
    t.do("publish")
    t.do("put", ".save", b"replacement")
    t.do("chmod", ".save", 0o700)
    t.do("fsync", ".save")
    t.do("rename", ".save", "work/doc")
    t.do("reopen")
    t.do("publish")
    t.do("put", "prior", b"old")
    t.do("publish")
    t.do("write", "work/doc", b"NEW", 0)
    t.do("rename", "work/doc", "prior")
    t.do("rename", "prior", "prior")
    t.do("reopen")
    t.do("publish")


def directories(t):
    t.do("mkdir", "a")
    t.do("mkdir", "a/sub")
    t.do("put", "a/sub/f", b"published")
    t.do("publish")
    t.do("write", "a/sub/f", b"dirty", 2)
    t.do("put", "a/local", b"new")
    t.do("mkdir", "b")
    t.do("rename", "a", "b")
    t.do("reopen")
    t.do("publish")
    t.do("rename", "b/sub/f", "b/moved")
    t.do("remove", "b/sub", True)
    t.do("publish")


def errors(t):
    t.do("put", "file", b"unchanged")
    t.do("mkdir", "dir")
    t.do("mkdir", "dir/sub")
    t.do("create", "file", error=errno.EEXIST)
    t.do("mkdir", "file", error=errno.EEXIST)
    t.do("create", "file/sub", error=errno.ENOTDIR)
    t.do("remove", "missing", error=errno.ENOENT)
    t.do("remove", "dir", True, error=errno.ENOTEMPTY)
    t.do("rename", "missing", "file", error=errno.ENOENT)
    t.do("rename", "dir", "dir/sub/child", error=errno.EINVAL)
    t.do("rename", "file", "dir", error=errno.EISDIR)
    t.do("rename", "dir", "file", error=errno.ENOTDIR)
    t.do("publish")


def truncate(t):
    t.do("put", "file", bytes(range(256)) * 1025)
    t.do("publish")
    t.do("write", "file", b"across", PAGE - 3)
    t.do("truncate", "file", PAGE - 1)
    t.do("truncate", "file", 2 * PAGE + 9)
    t.do("read", "file", 27, PAGE - 5)
    t.do("fsync", "file")
    t.do("reopen")
    t.do("publish")
    t.do("truncate", "file", 0)
    t.do("write", "file", b"", 2 * PAGE)
    t.do("write", "file", b"!", 2 * PAGE)
    t.do("append", "file", b"tail")
    t.do("fsync", "file")
    t.do("publish")


def fsync(t):
    t.do("put", "first", b"before")
    t.do("publish")
    t.do("write", "first", b"after", 0)
    t.do("put", "second", b"new")
    for path in ("first", "second"):
        t.do("fsync", path)
    if isinstance(t.target, Drive):
        t.target.check_queue(2)
    t.do("reopen")
    t.do("publish")


def retained(t, change):
    t.do("put", "doc", b"first")
    t.do("publish")
    if change == "replace":
        t.do("put", "new", b"second")
    with t.oracle.handle("doc") as old, t.target.handle("doc") as other:
        if change == "replace":
            t.do("rename", "new", "doc")
        elif change == "unlink":
            t.do("remove", "doc")
            t.do("put", "doc", b"second")
        else:
            t.do("rename", "doc", "moved")
        t.step = f"read original handle after {change}"
        expected = t.oracle.read(old, 16, 0)
        check(expected == b"first", "native handle lost the original")
        try:
            actual = t.target.read(other, 16, 0)
        except OSError as exc:
            if isinstance(t.target, Drive) and change != "move" and exc.errno == errno.ESTALE:
                raise Gap(f"retained inode returns ESTALE after {change}, native fd reads 'first'") from exc
            raise
        check(actual == expected, "retained handle followed the wrong file")
        for fs, handle in ((t.oracle, old), (t.target, other)):
            check(fs.write(handle, b"past", 0) == 4, "short retained write")
            fs.truncate(handle, 4)
            fs.fsync(handle)
            check(fs.read(handle, 16, 0) == b"past", "lost retained write")
        t.verify()
    t.do("publish")


def rejected(code, operation, *args, **kwargs):
    try:
        operation(*args, **kwargs)
    except OSError as exc:
        if exc.errno != code:
            raise
    else:
        raise AssertionError(f"{operation.__name__} should raise {errno.errorcode[code]}")


def negative_truncate(t):
    t.do("put", "file", b"unchanged")
    t.do("truncate", "file", -1, error=errno.EINVAL)
    t.do("reopen")
    t.do("publish")
    t.do("truncate", "file", -1, error=errno.EINVAL)
    if isinstance(t.target, Drive):
        fs = t.target.fs
        t.step = "truncate above the configured file limit"
        rejected(errno.EFBIG, fs.setattr, fs.lookup(1, "file"), size=fs.limit + 1)
        t.target.check_queue(0)
        t.verify()


def timestamp(t):
    t.do("put", "file", b"unchanged")
    t.do("publish")
    original = t.target.mtime("file")
    stamp = 1_700_000_000_000_000_000
    t.do("settime", "file", stamp)
    check(t.oracle.mtime("file") == t.target.mtime("file") == stamp, "mtime not set")
    t.do("fsync", "file")
    t.do("reopen")
    check(t.oracle.mtime("file") == stamp, "native mtime lost")
    observed = t.target.mtime("file")
    if isinstance(t.target, Drive) and observed == original != stamp:
        raise Gap("clean-file mtime hint is lost on journal reopen")
    check(observed == stamp, "mtime lost on reopen")


def links(t, symbolic):
    t.do("put", "doc", b"first")
    t.step = "symlink" if symbolic else "hardlink"
    for fs in (t.oracle, t.target):
        if isinstance(fs, Drive):
            from nfs_links import Client, opaque

            client = Client(fs)
            doc = opaque(client.lookup(client.root, b"doc"))
            directory = opaque(client.root) + opaque(b"alias")
            if symbolic:
                status = client.symlink(client.root, b"alias", b"doc", (0, 10004))
                if not status:
                    client.call(12, directory)
                    t.verify()
                    return
                client.call(5, doc, (10004,))
            else:
                client.call(15, doc + directory, (10004,))
            t.verify()
            operation = "SYMLINK and READLINK" if symbolic else "LINK"
            raise Gap(f"NFSv3 {operation} unsupported (10004)")
        doc, alias = fs.root / "doc", fs.root / "alias"
        if symbolic:
            alias.symlink_to("doc")
            check(alias.is_symlink() and os.readlink(alias) == "doc", "wrong link target")
        else:
            os.link(doc, alias)
            check(doc.stat().st_nlink == alias.stat().st_nlink == 2, "wrong hard link count")
        check(doc.samefile(alias), "alias refers to another inode")
        alias.write_bytes(b"edit")
        check(doc.read_bytes() == b"edit", "alias write not visible")
        doc.unlink()
        if symbolic:
            check(alias.is_symlink() and not alias.exists(), "expected dangling symlink")
            doc.write_bytes(b"new")
            check(alias.read_bytes() == b"new", "symlink did not follow recreated name")
        else:
            check(alias.read_bytes() == b"edit" and alias.stat().st_nlink == 1, "lost hard link")
            doc.write_bytes(b"new")
            check(not doc.samefile(alias), "recreated file aliases old data")
        alias.unlink()
        check(doc.read_bytes() == b"new", "unlinking alias changed doc")
        doc.write_bytes(b"first")
    t.verify()


def normalized_name(t):
    # Each U+0958 expands to two three-byte code points even in NFC.
    long_name = "\u0958" * 43
    if not isinstance(t.target, Drive):
        t.do("put", long_name, b"data")
        t.do("fsync", long_name)
        return

    drive = t.target
    t.do("put", "doc", b"data")
    t.do("mkdir", "folder")
    for pending in (1, 0):
        fs = drive.fs
        pin = fs.pin
        for name in (long_name, "\u0958" * 42 + "abcd", "e\u0301" * 86):
            t.step = f"reject overlong component with {pending} pending edits"
            rejected(errno.ENAMETOOLONG, drive.create, name)
            rejected(errno.ENAMETOOLONG, drive.mkdir, name)
            rejected(errno.ENAMETOOLONG, drive.rename, "doc", name)
            rejected(errno.ENAMETOOLONG, drive.rename, "folder", name)
        drive.check_queue(pending)
        check(fs.api.head("main") == pin, "rejected name changed the branch")
        t.do("reopen")
        t.do("publish")

    t.step = "publish and rename an exactly 255-byte NFC component"
    boundary = "\u0958" * 42 + "abc"
    canonical = unicodedata.normalize("NFC", boundary)
    check(len(canonical.encode()) == 255, "invalid component fixture")
    put(t.oracle, canonical, b"edge")
    put(drive, boundary, b"edge")
    t.do("fsync", canonical)
    t.do("publish")
    t.do("remove", canonical)
    t.oracle.rename("doc", canonical)
    drive.rename("doc", boundary)
    t.do("publish")
    descendant_limits(t)


def descendant_limits(t):
    # Exercise the drive's relative path limit independently of host PATH_MAX.
    t.step = "build a 4091-byte relative path"
    drive = t.target
    drive.mkdir("r")
    parent = "r"
    for _ in range(15):
        parent += "/" + "d" * 255
        drive.mkdir(parent)
    leaf = parent + "/" + "f" * 249
    check(len(leaf.encode()) == 4091, "invalid path fixture")
    put(drive, leaf, b"edge")
    for pending in (1, 0):
        t.step = f"reject 4096-byte descendant with {pending} pending edits"
        fs = drive.fs
        pin = fs.pin
        before = snapshot(drive)
        # U+0958 takes three bytes on input and six after normalization.
        rejected(errno.ENAMETOOLONG, drive.rename, "r", "\u0958")
        drive.check_queue(pending)
        check(fs.api.head("main") == pin, "rejected move changed the branch")
        compare(before, snapshot(drive))
        drive.restart()
        compare(before, snapshot(drive))
        drive.restart(publish=True)
        compare(before, snapshot(drive))

    t.step = "rename to an exactly 4095-byte descendant"
    drive.rename("r", "valid")
    drive.restart(publish=True)
    with drive.handle("valid" + leaf[1:]) as ino:
        check(drive.read(ino, 5, 0) == b"edge", "boundary rename lost data")


def randomized(t, seed, steps):
    rng = random.Random(seed)
    folders = ("left", "right")
    for folder in folders:
        t.do("mkdir", folder)
    paths = [f"{folder}/{name}" for folder in folders
             for name in ("doc", ".save", "space name", "-dash", "影片")]
    t.do("put", paths[0], b"initial")
    t.do("publish")
    t.counts.clear()
    for _ in range(steps):
        live = [path for path in paths if path in t.tree]
        vacant = [path for path in paths if path not in t.tree]
        op = rng.choice(("write", "write", "truncate", "read", "append", "rename",
                         "remove", "chmod", "fsync", "put", "reopen", "publish"))
        if not live or (op == "put" and vacant):
            t.do("put", rng.choice(vacant), rng.randbytes(rng.randrange(4097)))
            continue
        path = rng.choice(live)
        size = len(t.tree[path][1])
        offset = rng.choice((0, max(0, size - 1), size, PAGE - 2, PAGE, 2 * PAGE + 1,
                             rng.randrange(size + 512)))
        if op in ("put", "write"):
            t.do("write", path, rng.randbytes(rng.randrange(4097)), offset)
        elif op == "read":
            t.do("read", path, rng.randrange(8193), offset)
        elif op == "truncate":
            t.do("truncate", path, offset)
        elif op == "append":
            t.do("append", path, rng.randbytes(rng.randrange(2049)))
        elif op == "rename":
            t.do("rename", path, rng.choice(paths))
        elif op == "chmod":
            t.do("chmod", path, rng.choice((0o600, 0o700)))
        elif op in ("reopen", "publish"):
            t.do(op)
        else:
            t.do(op, path)
    t.step = f"final verification after step {steps}"
    if isinstance(t.target, Drive):
        t.target.restart(publish=True)
    t.verify()
