#!/usr/bin/env python3
"""Sync ordinary POSIX files with an Astra branch. Requires Python 3.10+ and astra.py.

Set ASTRA_URL and ASTRA_TOKEN_FILE. Start with a new directory or explicitly
allow the first import of existing files. Deletions propagate in both directions.
"""

from __future__ import annotations

import argparse
import contextlib
import errno
import fcntl
import hashlib
import json
import os
import re
import secrets
import shutil
import sqlite3
import stat
import sys
import time
import unicodedata
from collections import Counter
from pathlib import Path

if __package__:
    from . import astra
else:
    # Isolated Python omits the script directory. Never import from the work tree.
    import importlib.util

    client = Path(__file__).resolve().with_name("astra.py")
    if not client.is_file():
        raise SystemExit("astra-sync: place astra.py beside astra_sync.py")
    spec = importlib.util.spec_from_file_location("astra", client)
    astra = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(astra)

require = astra.require
DIR = "dir"
MESSAGE = "Astra folder sync"
UNCERTAIN = (
    "cannot verify an interrupted upload. Keep this folder and its sync state, "
    "check the branch history and gateway receipts, then retry"
)
HISTORY_LIMIT = 4096
HISTORY_PAGE = 64
HISTORY_CHANGED = (
    "branch history moved backward or diverged. Sync is paused; keep the local folder "
    "and its state, then restore the newer branch or start a new working folder"
)
HISTORY_UNPROVEN = (
    "branch history continuity could not be proved within 4096 commits. Sync is paused; "
    "keep the local folder and its state for review"
)
HISTORY_LEGACY = (
    "branch history cannot be verified for this existing working folder. Sync is paused; "
    "keep its files and state, then review a new working folder"
)
PRIVATE = re.compile(rb"astra_v1_[a-f0-9]{64}|-----BEGIN [A-Z ]{0,48}PRIVATE KEY-----")
SENSITIVE_NAME = re.compile(r"(?:^|[._-])(credentials?|secrets?|tokens?)(?:[._-]|$)")


class HistoryChanged(astra.Error):
    """A remote head cannot safely replace the locally trusted branch history."""


def ignored(part):
    name = part.casefold()
    return (
        name.startswith((".", "id_rsa", "id_ed25519", "id_ecdsa", "id_dsa"))
        or name in {
            "__macosx", "icon\r", "thumbs.db", "desktop.ini", "clients.json", "auth.json"
        }
        or name.endswith(("~", ".key", ".pem", ".p12", ".pfx", ".jks", ".kdbx"))
        or SENSITIVE_NAME.search(name) or "astra_v1_" in name
    )


def dependency_tree(path):
    return any(part.casefold() == "node_modules" for part in path.split("/"))


def excluded_dependency_path(path, *, root=False):
    inside = root
    for part in path.split("/"):
        if ignored(part):
            return inside
        if part.casefold() == "node_modules":
            inside = True
    return False


def checked(path):
    astra.relative(path)
    parts = path.split("/")
    require(
        len(parts) <= 128 and path.isprintable() and not any(map(ignored, parts)),
        "unsupported or protected sync path",
    )
    return path


def ancestors(path):
    while path := path.rpartition("/")[0]:
        yield path


def physical(path):
    path = Path(os.path.abspath(path))
    if sys.platform == "darwin" and path.parts[1:2] in (("tmp",), ("var",), ("etc",)):
        return Path("/private").joinpath(*path.parts[1:])
    return path


@contextlib.contextmanager
def directory(root, parts, *, create=False):
    """Resolve one component per syscall. Never follow a symlink in either direction."""
    fd = os.open("/", astra.DIRECTORY) if root is None else os.dup(root)
    try:
        for part in parts:
            if create:
                with contextlib.suppress(FileExistsError):
                    os.mkdir(part, 0o700, dir_fd=fd)
            child = os.open(part, astra.DIRECTORY, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def info(fd, name):
    try:
        return os.stat(name, dir_fd=fd, follow_symlinks=False)
    except FileNotFoundError:
        return None


def identity(st):
    return [st.st_dev, st.st_ino]


def stamp(st):
    return list(astra.stamp(st))


def same(a, b):
    return a is not None and b is not None and os.path.samestat(a, b)


def finder_metadata(source, target, path, *, replacing=False, snapshot=False):
    """Darwin's Python os module lacks descriptor-based xattr functions."""
    try:
        import ctypes
    except ImportError:
        raise astra.Error("macOS file metadata requires Python ctypes") from None
    libc = ctypes.CDLL(None, use_errno=True)
    read = libc.fgetxattr
    read.restype = ctypes.c_ssize_t
    read.argtypes = (
        ctypes.c_int, ctypes.c_char_p, ctypes.c_void_p, ctypes.c_size_t,
        ctypes.c_uint32, ctypes.c_int,
    )
    libc.fsetxattr.argtypes = read.argtypes
    protected = (b"com.apple.ResourceFork", b"com.apple.quarantine")
    tags = (b"com.apple.metadata:_kMDItemUserTags", b"com.apple.metadata:kMDItemFinderComment")
    if snapshot:
        # Record only the metadata we actually carry. A missing tag differs from an empty tag.
        digest = hashlib.sha256((os.fstat(source).st_mode & 0o600).to_bytes(2, "big"))
    keys = protected + tags if target is not None or snapshot else protected[:2 if replacing else 1]
    for key in keys:
        size = read(source, key, None, 0, 0, 0)
        if size < 0:
            code = ctypes.get_errno()
            if code in (errno.ENOATTR, errno.ENOTSUP):
                continue
            raise OSError(code, os.strerror(code))
        require(key in tags, f"preserve {path!r} separately, found {key.decode()}")
        require(size <= 65536, "oversized Finder metadata")
        buf = ctypes.create_string_buffer(size)
        if read(source, key, buf, size, 0, 0) != size:
            raise astra.Conflict("Finder metadata changed during sync")
        if snapshot:
            digest.update(key + size.to_bytes(4, "big") + buf.raw)
        if target is not None and libc.fsetxattr(target, key, buf, size, 0, 0) != 0:
            code = ctypes.get_errno()
            raise OSError(code, os.strerror(code))
    if snapshot:
        return digest.hexdigest()


def local_metadata(source, target, path, *, keep_tags=True, snapshot=False):
    """Never grant executable or shared access, or promote a trust decision to new bytes."""
    digest = None
    if keep_tags and sys.platform == "darwin":
        digest = finder_metadata(source, target, path, snapshot=snapshot)
    elif keep_tags and target is not None and hasattr(os, "listxattr"):
        for key in set(os.listxattr(source)) & {"user.xdg.tags", "user.xdg.comment"}:
            os.setxattr(target, key, os.getxattr(source, key))
    if target is not None:
        os.fchmod(target, os.fstat(source).st_mode & 0o600)
    return digest


class Digest:
    """Check visible files and hash incoming bytes without a second disk read."""

    def __init__(self, output=None):
        self.output = output
        self.sha = hashlib.sha256()
        self.tail = b""

    def write(self, block):
        for data in (self.tail + block[:128], block):
            if b"astra_v1_" in data or b"-----BEGIN " in data:
                require(not PRIVATE.search(data), "refusing a credential in the sync folder")
        self.tail = (self.tail + block[-128:])[-128:]
        self.sha.update(block)
        return self.output.write(block) if self.output else len(block)


class Source:
    """Do not send a block if the checked source changed while it was read."""

    def __init__(self, stream, observed):
        self.stream, self.seek, self.observed = stream, stream.seek, observed

    def read(self, count):
        data = self.stream.read(count)
        if stamp(os.fstat(self.stream.fileno())) != self.observed:
            raise astra.Conflict("file changed during upload")
        return data


class Ledger:
    """One private SQLite transaction per completed file or recoverable local intent."""

    def __init__(self, connection):
        self.db = connection
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.execute("CREATE TABLE IF NOT EXISTS state (key TEXT PRIMARY KEY, value TEXT)")

    def get(self, key):
        row = self.db.execute("SELECT value FROM state WHERE key=?", (key,)).fetchone()
        return json.loads(row[0]) if row else None

    def rows(self, prefix):
        items = self.db.execute("SELECT key,value FROM state WHERE key GLOB ?", (prefix + "*",))
        return {checked(key[1:]): json.loads(value) for key, value in items}

    def put(self, key, value):
        if value is None:
            self.db.execute("DELETE FROM state WHERE key=?", (key,))
        else:
            self.db.execute("INSERT OR REPLACE INTO state VALUES (?,?)", (key, json.dumps(value)))


def _local_apfs(fd):
    """Check the opened directory, without trusting a path or a mount name."""
    if sys.platform != "darwin":
        return False
    try:
        import ctypes
        fstatfs = ctypes.CDLL(None).fstatfs64
    except (ImportError, AttributeError):
        return False

    class StatFS(ctypes.Structure):
        # Darwin struct statfs64 from <sys/mount.h>.
        _fields_ = [
            ("sizes", ctypes.c_uint64 * 6), ("fsid", ctypes.c_uint64),
            ("owner", ctypes.c_uint32), ("kind", ctypes.c_uint32),
            ("flags", ctypes.c_uint32), ("subtype", ctypes.c_uint32),
            ("fstype", ctypes.c_char * 16), ("paths", ctypes.c_char * 2048),
            ("reserved", ctypes.c_uint32 * 8),
        ]

    volume = StatFS()
    local, readonly = 0x1000, 0x1  # MNT_LOCAL, MNT_RDONLY
    return (fstatfs(fd, ctypes.byref(volume)) == 0 and volume.fstype == b"apfs"
            and volume.flags & (local | readonly) == local)


def _open_ledger(stack, state, key, local_wal, require_binding):
    private = stack.enter_context(directory(None, state.parts[1:], create=not require_binding))
    st = os.fstat(private)
    require(
        st.st_uid == os.geteuid() and not st.st_mode & 0o077, "use a private state directory"
    )
    wal_error = "sync WAL requires private state on local writable macOS APFS"
    if local_wal:
        require(_local_apfs(private), wal_error)

    def check_file(item):
        require(
            stat.S_ISREG(item.st_mode) and item.st_nlink == 1 and item.st_uid == os.geteuid()
            and item.st_dev == st.st_dev and not item.st_mode & 0o077,
            "invalid private sync state",
        )

    def open_file(name):
        prior = info(private, name)
        if prior is not None:
            check_file(prior)
        flags = os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK
        if not require_binding:
            flags |= os.O_CREAT
        fd = os.open(name, flags, 0o600, dir_fd=private)
        stack.callback(os.close, fd)
        current = os.fstat(fd)
        check_file(current)
        require(prior is None or same(prior, current), "sync state replaced")
        return fd

    # Lock before touching SQLite files. Even closing another descriptor for
    # an active database can release this process's POSIX record locks.
    lock = open_file(key + ".lock")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        raise astra.Error("sync already running for this folder") from None
    companions = set()
    for suffix in ("-journal", "-wal", "-shm"):
        item = info(private, key + suffix)
        if item is not None:
            check_file(item)
            companions.add(suffix)
    has_wal = bool(companions & {"-wal", "-shm"})
    if companions:
        main = info(private, key)
        require(main is not None and (not has_wal or main.st_size >= 100),
                "orphaned sync journal")
    dbfd = open_file(key)
    # WAL persists in SQLite's file format (read/write versions at 18/19)
    # even after a clean checkpoint removes both sidecars.
    has_wal = has_wal or 2 in os.pread(dbfd, 2, 18)
    if has_wal and not local_wal:
        require(_local_apfs(private), wal_error)
    with directory(None, state.parts[1:]) as current:
        require(same(st, os.fstat(current)) and same(os.fstat(dbfd), info(current, key))
                and same(os.fstat(lock), info(current, key + ".lock")), "sync state replaced")
    uri = (state / key).as_uri() + "?mode=rw"
    db = stack.enter_context(contextlib.closing(sqlite3.connect(uri, uri=True)))
    ledger = Ledger(db)
    if local_wal or has_wal:
        # On opt-out SQLite must recover and checkpoint a hot WAL itself.
        mode = "wal" if local_wal else "delete"
        require(db.execute("PRAGMA journal_mode=" + mode).fetchone() == (mode,)
                and db.execute("PRAGMA synchronous").fetchone() == (2,),
                "could not set durable sync journal mode")
    return ledger


@contextlib.contextmanager
def workspace(args, origin, *, pipe_token=False, local_wal=False, require_binding=False,
              guard_open_files=False):
    """Opt into WAL only for private local Mac state. Back up via SQLite's backup API."""
    require(not guard_open_files or sys.platform == "darwin", "open-file guard requires macOS")
    work = physical(args.directory)
    state = physical(args.state_dir)
    token = None if pipe_token else os.getenv("ASTRA_TOKEN_FILE")
    require(pipe_token or token, "set ASTRA_TOKEN_FILE to a private bearer token file")
    require(
        not physical(Path.home()).is_relative_to(work) and not ignored(work.name)
        and not work.is_relative_to(state) and not state.is_relative_to(work)
        and (pipe_token or not physical(Path(token).resolve()).is_relative_to(work)),
        "choose a dedicated sync folder separate from home, token and state",
    )
    key = hashlib.sha256(os.fsencode(work)).hexdigest() + ".sqlite3"
    with contextlib.ExitStack() as stack:
        ledger = _open_ledger(stack, state, key, local_wal, require_binding)
        binding = ledger.get("binding")
        require(not require_binding or binding is not None, "missing sync folder binding")
        parent = stack.enter_context(directory(None, work.parts[1:-1]))
        if binding is None:
            with contextlib.suppress(FileExistsError):
                os.mkdir(work.name, 0o700, dir_fd=parent)
        root = stack.enter_context(directory(parent, [work.name]))
        root_info = os.fstat(root)
        require(
            root_info.st_uid == os.geteuid() and not root_info.st_mode & 0o022,
            "choose a folder you own without group or other write access",
        )
        try:
            fcntl.flock(root, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise astra.Error("sync already running for this folder") from None
        expected = {
            "version": 1, "origin": origin, "branch": args.branch, "subtree": args.subtree,
            "directory": str(work), "identity": identity(root_info),
        }
        if binding is None:
            require(
                args.import_existing or not os.listdir(root),
                "initial folder is not empty, review files before using --import-existing",
            )
        else:
            require(binding == expected, "folder identity, gateway, branch or subtree changed")
        yield Folder(
            root, work, ledger, expected, args.import_existing, guard_open_files=guard_open_files
        )


def rename_exclusive(src_fd, name, dst_fd, target):
    """Publish a verified Mac file without briefly creating a second link."""
    require(sys.platform == "darwin", "exclusive file installation requires macOS")
    import ctypes
    rename = ctypes.CDLL(None, use_errno=True).renameatx_np
    rename.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint)
    if rename(src_fd, os.fsencode(name), dst_fd, os.fsencode(target), 0x4):  # RENAME_EXCL
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code))


class _FileBusy(astra.Interrupted):
    """A guarded local unlink found an open descriptor."""


class Folder:
    def __init__(self, root, work, ledger, binding, allow_import, *, guard_open_files=False):
        self.root = root
        self.work = work
        self.ledger = ledger
        self.binding = binding
        self.dependency_root = dependency_tree(str(work)) or dependency_tree(binding["subtree"])
        self.allow_import = allow_import
        self.guard_open_files = guard_open_files
        if guard_open_files:
            self.check_guard()

    @staticmethod
    def unlink_idle(fd, name):
        """Darwin unlinkat(2) with AT_NODELETEBUSY. Readers also count as busy."""
        require(sys.platform == "darwin", "open-file guard requires macOS")
        try:
            import ctypes
            unlinkat = ctypes.CDLL(None, use_errno=True).unlinkat
        except (ImportError, AttributeError):
            raise astra.Error("open-file guard unavailable") from None
        unlinkat.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int)
        if unlinkat(fd, os.fsencode(name), 0x4000) == 0:  # AT_NODELETEBUSY in sys/fcntl.h
            return
        code = ctypes.get_errno()
        if code == errno.EBUSY:
            raise _FileBusy("file still open, retrying")
        if code in (errno.EINVAL, errno.ENOTSUP, errno.ENOSYS):
            raise astra.Error("open-file guard unsupported on this volume")
        raise OSError(code, os.strerror(code))

    def check_guard(self):
        # Older kernels can silently ignore an unknown flag. Exercise it on
        # a disposable file on this volume, never on the last link to user data.
        name = ".astra-check-" + secrets.token_hex(16)
        alias = name + "-link"
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
        with os.fdopen(os.open(name, flags, 0o600, dir_fd=self.root), "wb") as check:
            st = os.fstat(check.fileno())
            try:
                # Test the same two-link case as a real displacement.
                os.link(
                    name, alias, src_dir_fd=self.root, dst_dir_fd=self.root, follow_symlinks=False
                )
                try:
                    self.unlink_idle(self.root, alias)
                except _FileBusy:
                    return
                raise astra.Error("open-file guard ignored on this volume")
            finally:
                for item in (alias, name):
                    if same(st, info(self.root, item)):
                        os.unlink(item, dir_fd=self.root)

    def probe_idle(self, tmp, old, previous, *, parent=None, name="old"):
        # Before download the visible name stays in place. Probe again after
        # displacement, since an editor may open it during the transfer.
        fd = tmp if parent is None else parent
        if (not old or not stat.S_ISREG(old.st_mode) or old.st_nlink != 1
                or identity(old) != previous[:2] or parent is not None and stamp(old) != previous):
            raise astra.Conflict("local file changed during replacement")
        try:
            os.link(name, "probe", src_dir_fd=fd, dst_dir_fd=tmp, follow_symlinks=False)
        except FileNotFoundError:
            if parent is None:
                raise
            raise astra.Conflict("file moved before replacement") from None
        self.unlink_idle(tmp, "probe")
        current = info(fd, name)
        if parent is None:
            require(same(old, current), "displaced file changed, manual recovery required")
        elif not same(old, current) or current.st_nlink != 1 or stamp(current)[:4] != previous[:4]:
            raise astra.Conflict("local file changed during replacement")
        return current

    def check_root(self):
        with directory(None, self.work.parts[1:]) as current:
            require(same(os.fstat(current), os.fstat(self.root)), "sync folder moved or replaced")

    def parent(self, path):
        return directory(self.root, checked(path).split("/")[:-1])

    def unchanged(self, path, row):
        self.check_root()
        try:
            with self.parent(path) as fd:
                actual = info(fd, path.rpartition("/")[2])
        except FileNotFoundError:
            actual = None
        if row is None:
            ok = actual is None
        elif row["sha"] == DIR:
            ok = actual is not None and identity(actual) == row["stamp"]
        else:
            ok = actual is not None and stamp(actual) == row["stamp"]
        if not ok:
            raise astra.Conflict("local file changed, rescanning")

    def scan(self, base, token):
        self.check_root()
        files, protected = {}, set()

        def visit(fd, prefix):
            for name in os.listdir(fd):
                if ignored(name):
                    require(
                        not excluded_dependency_path(prefix + name, root=self.dependency_root),
                        "incomplete node_modules: excluded paths require a reviewed folder copy",
                    )
                    protected.update(ancestors(prefix + name))
                    continue
                path = checked(prefix + name)
                current = info(fd, name)
                if current is None:
                    raise astra.Conflict("local file moved during scan")
                require(
                    current.st_dev == os.fstat(self.root).st_dev and current.st_uid == os.geteuid(),
                    "foreign owner or nested mount in sync folder",
                )
                if stat.S_ISDIR(current.st_mode):
                    with directory(fd, [name]) as child:
                        require(same(current, os.fstat(child)), "directory changed during scan")
                        files[path] = {"sha": DIR, "stamp": identity(current)}
                        visit(child, path + "/")
                    continue
                require(
                    stat.S_ISREG(current.st_mode) and current.st_nlink == 1
                    and not same(current, token),
                    "links, special files and token files are not supported",
                )
                old = base.get(path, {})
                mark = stamp(current)
                if old.get("stamp") == mark:
                    digest = old["sha"]
                else:
                    with astra.regular(name, directory=fd) as stream:
                        if stamp(os.fstat(stream.fileno())) != mark:
                            raise astra.Conflict("file changed during scan")
                        sink = Digest()
                        shutil.copyfileobj(stream, sink, astra.BLOCK)
                        digest = sink.sha.hexdigest()
                        if stamp(os.fstat(stream.fileno())) != mark:
                            raise astra.Conflict("file changed during scan")
                files[path] = {"sha": digest, "stamp": mark}

        visit(self.root, "")
        return files, protected

    def mkdir(self, path):
        name = path.rpartition("/")[2]
        with self.parent(path) as fd:
            os.mkdir(name, 0o700, dir_fd=fd)
            os.fsync(fd)
            return {"sha": DIR, "stamp": identity(info(fd, name))}

    def rmdir(self, path, row):
        self.unchanged(path, row)
        with self.parent(path) as fd:
            if "review_stamp" in row and self.review_stamp(path, row, parent=fd) != row["review_stamp"]:
                raise astra.Conflict("folder changed since deletion review")
            try:
                os.rmdir(path.rpartition("/")[2], dir_fd=fd)
            except OSError as exc:
                if exc.errno == errno.ENOTEMPTY:
                    raise astra.Conflict("local folder is no longer empty") from None
                raise
            os.fsync(fd)

    def move_metadata(self, path, row):
        with self.parent(path) as fd, astra.regular(path.rpartition("/")[2], directory=fd) as src:
            digest = finder_metadata(src.fileno(), None, path, snapshot=True)
            if stamp(os.fstat(src.fileno())) != row["stamp"]:
                raise astra.Conflict("move metadata changed during sync")
            return digest

    def review_stamp(self, path, row, *, parent=None):
        """Bind offline deletion approval to the exact file or directory."""
        if row["sha"] == DIR:
            # Staging a child changes directory size and timestamps. Compare
            # the directory identity, permissions and actual Finder metadata.
            root, parts = ((self.root, checked(path).split("/")) if parent is None
                           else (parent, [path.rpartition("/")[2]]))
            with directory(root, parts) as fd:
                st = os.fstat(fd)
                if identity(st) != row["stamp"]:
                    raise astra.Conflict("folder changed during review")
                meta = finder_metadata(fd, None, path, snapshot=True) if sys.platform == "darwin" else None
                if stamp(os.fstat(fd)) != stamp(st):
                    raise astra.Conflict("folder metadata changed during review")
                return [*row["stamp"], getattr(st, "st_birthtime", None), st.st_uid, st.st_gid,
                        stat.S_IMODE(st.st_mode), meta]
        with self.parent(path) as fd:
            current = info(fd, path.rpartition("/")[2])
        if not current or stamp(current) != row["stamp"]:
            raise astra.Conflict("file changed during review")
        if sys.platform != "darwin":
            return row["stamp"]
        # A guarded busy probe changes ctime even if the editor did nothing.
        # Compare the actual mode and Finder metadata across retries.
        return [*row["stamp"][:4], stat.S_IMODE(current.st_mode), self.move_metadata(path, row)]

    def replicated(self, path, tmp, old, job, *, conflict=None):
        """Check displaced bytes against the baseline or the planned conflict copy."""
        previous = conflict or self.ledger.get("F" + path)
        if previous is None or old.st_nlink != 1:
            return False
        replacing = bool(job.get("incoming"))
        reverting = job.get("reused")
        with astra.regular("old", directory=tmp) as stream:
            if not conflict and sys.platform == "darwin":
                # Recheck after displacement, including cleanup after a busy retry.
                check = bool(reverting or (not replacing and previous.get("move_meta")))
                meta = finder_metadata(stream.fileno(), None, path, replacing=replacing, snapshot=check)
                require(
                    not check or meta == previous.get("move_meta"),
                    "local metadata changed during a move, keep both files for review",
                )
            if reverting:
                # Only a verified successor may change the stale copy's owner mode.
                if sys.platform != "darwin" or previous.get("moved_to") != reverting[0]:
                    return False
                with astra.regular("new", directory=tmp) as new:
                    if finder_metadata(new.fileno(), None, path, snapshot=True) != job.get("move_meta"):
                        return False
            elif replacing and not conflict:
                new = info(tmp, "new")
                if new is None or new.st_mode & 0o600 != old.st_mode & 0o600:
                    return False
            digest = Digest()
            shutil.copyfileobj(stream, digest, astra.BLOCK)
            return (
                digest.sha.hexdigest() == previous["sha"]
                and stamp(os.fstat(stream.fileno())) == stamp(old)
            )

    def commit_install(self, job, row):
        # Retire the source in the same transaction that records its verified
        # replacement. Keep its baseline until install() can safely remove it.
        with self.ledger.db:
            for source in job.get("reused", ()):
                key = "F" + checked(source)
                old = self.ledger.get(key)
                require(
                    row and old and old["id"] == row["id"] and old["sha"] == row["sha"],
                    "changed move baseline",
                )
                if source == job["reused"][0]:
                    old.pop("move_meta", None)
                    if "move_meta" in job:
                        old["move_meta"] = job["move_meta"]
                self.ledger.put(key, dict(old, moved_to=job["path"]))
            self.ledger.put("F" + job["path"], row)
            self.ledger.put("local", dict(job, done=True))

    def recover(self):
        """Undo an interrupted displacement or finish removing our own staging links."""
        job = self.ledger.get("local")
        if not job:
            return
        path, stage = checked(job["path"]), job["stage"]
        require(re.fullmatch(r"\.astra-sync-[0-9a-f]{32}", stage), "invalid local journal")
        name = path.rpartition("/")[2]
        with self.parent(path) as fd:
            st = info(fd, stage)
            if st is not None:
                require(identity(st) == job["identity"], "sync staging folder changed")
                with directory(fd, [stage]) as tmp:
                    require(
                        set(os.listdir(tmp)) <= {"old", "new", "probe"},
                        "unexpected sync staging entry, manual recovery required",
                    )
                    old, new, target = info(tmp, "old"), info(tmp, "new"), info(fd, name)
                    if new is not None:
                        # Exclusive publication consumes "new". A file found
                        # under that name later may belong to someone else.
                        expected = job.get("staged") or job.get("incoming", {}).get("stamp", [])[:2]
                        require(
                            stat.S_ISREG(new.st_mode) and identity(new) == expected,
                            "unexpected staged file, manual recovery required",
                        )
                    guarded = self.guard_open_files or job.get("guard_open_files")
                    probe = info(tmp, "probe") if job.get("guard_open_files") else None
                    if probe is not None:
                        # A crash or EBUSY left the extra link. Never remove an
                        # unfamiliar file or mistake this alias for an editor save.
                        owner = old if old is not None else target
                        require(
                            not job.get("done") and same(owner, probe) and probe.st_nlink == 2
                            and stat.S_ISREG(probe.st_mode) and job["previous"]
                            and identity(probe) == job["previous"][:2],
                            "unexpected sync probe, manual recovery required",
                        )
                        os.unlink("probe", dir_fd=tmp)
                        old = info(tmp, "old")
                    saved = job.get("copy")
                    preserved = saved and same(old, info(fd, saved))
                    # An exclusive rename consumes the staged name. Trust the
                    # destination only if its recorded device and inode match.
                    consumed = job.get("exclusive") and new is None
                    installed = same(new, target) or (
                        consumed and target is not None and stat.S_ISREG(target.st_mode)
                        and identity(target) == job["incoming"]["stamp"][:2]
                    )
                    restored = same(old, target)
                    if old is not None:
                        # The user can edit the visible conflict file while we are
                        # stopped. In that case only release our second link.
                        returning = not job.get("done") and target is None and old.st_nlink == 1
                        width = 2 if preserved or restored or returning else 4
                        require(
                            stat.S_ISREG(old.st_mode) and job["previous"]
                            and stamp(old)[:width] == job["previous"][:width],
                            f"changed file retained in {stage}/old, manual recovery required",
                        )
                        if preserved or restored or returning:
                            # Restoring the visible name changes the link count
                            # and ctime. We release only our staging alias here.
                            job.pop("verified", None)
                        if not (preserved or restored):
                            if returning:
                                os.link("old", name, src_dir_fd=tmp, dst_dir_fd=fd)
                                os.fsync(fd)
                            else:
                                if guarded and not self.guard_open_files:
                                    self.check_guard()
                                verified = job.get("done") or (consumed and job.get("verified"))
                                if job.get("guard_open_files") and not verified:
                                    # A racing save can occupy the name before the
                                    # original probe finishes. Check before rehashing.
                                    old = self.probe_idle(tmp, old, job["previous"])
                                # The published baseline may already have advanced.
                                # Never drop an unfamiliar inode on restart.
                                safe = (
                                    job.get("verified") == stamp(old) if verified
                                    else target is not None and stat.S_ISREG(target.st_mode)
                                    and not saved and self.replicated(path, tmp, old, job)
                                )
                                require(safe, f"concurrent file in {stage}/old, manual recovery required")
                                job["verified"] = stamp(old)
                    if not job.get("done") and (
                        installed or preserved or (old and target and not restored)
                    ):
                        # A peer can change or revert the branch before restart.
                        # Installed bytes belong to their pinned incoming version.
                        # A missing target after saving a sibling is not a delete.
                        # Persist this before removing either recovery link.
                        os.fsync(fd)
                        self.commit_install(job, job.get("incoming") if installed else None)
                    if old is not None:
                        if job.get("verified"):
                            current = info(tmp, "old")
                            require(
                                current and stamp(current) == job["verified"] and current.st_nlink == 1,
                                f"changed file retained in {stage}/old, manual recovery required",
                            )
                        if guarded and job.get("verified"):
                            self.unlink_idle(tmp, "old")
                        else:
                            os.unlink("old", dir_fd=tmp)
                    if new is not None:
                        require(same(new, info(tmp, "new")), "staged file changed during recovery")
                        os.unlink("new", dir_fd=tmp)
                    os.fsync(tmp)
                os.rmdir(stage, dir_fd=fd)
                os.fsync(fd)
        with self.ledger.db:
            self.ledger.put("local", None)

    @contextlib.contextmanager
    def staging(self, fd, job, receive):
        """Journal the exact empty inode before handing it to any writer."""
        stage = job["stage"] = ".astra-sync-" + secrets.token_hex(16)
        os.mkdir(stage, 0o700, dir_fd=fd)
        created = info(fd, stage)
        require(created and stat.S_ISDIR(created.st_mode), "sync staging folder changed")
        job["identity"] = identity(created)
        recorded = False
        attempted = False
        try:
            os.fsync(fd)
            with directory(fd, [stage]) as tmp:
                require(same(created, os.fstat(tmp)), "sync staging folder changed")
                flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
                handle = (os.fdopen(os.open("new", flags, 0o600, dir_fd=tmp), "wb")
                          if receive else contextlib.nullcontext())
                with handle as stream:
                    if receive:
                        job["staged"] = identity(os.fstat(stream.fileno()))
                    attempted = True
                    with self.ledger.db:
                        self.ledger.put("local", job)
                    recorded = True
                    yield tmp, stream
        finally:
            if recorded:
                self.recover()
            elif attempted:
                # A failed SQLite commit can have an uncertain outcome.
                # Keep the stage if its receipt cannot be read.
                if self.ledger.get("local") == job:
                    self.recover()
            else:
                # Setup failed before any download or displacement. Remove
                # only the empty inode we opened and our own empty directory.
                with contextlib.suppress(OSError):
                    if same(created, info(fd, stage)):
                        if "staged" in job:
                            with directory(fd, [stage]) as tmp:
                                new = info(tmp, "new")
                                if new and not new.st_size and identity(new) == job["staged"]:
                                    os.unlink("new", dir_fd=tmp)
                        os.rmdir(stage, dir_fd=fd)
                        os.fsync(fd)

    def install(self, path, local, remote=None, download=None, copy=None, *, reused=None,
                revision=None):
        """Publish without overwriting a racing writer. Capture only the scanned inode."""
        name = path.rpartition("/")[2]
        with self.parent(path) as fd:
            def retain(target):
                try:
                    with astra.regular(name, directory=fd) as src:
                        if stamp(os.fstat(src.fileno())) != local["stamp"]:
                            raise astra.Conflict("file changed before replacement")
                        local_metadata(src.fileno(), target, path, keep_tags=not copy)
                except FileNotFoundError:
                    raise astra.Conflict("file moved before replacement") from None

            job = {
                "path": path, "previous": local and local["stamp"],
                "copy": copy and copy.rpartition("/")[2],
            }
            if revision is not None:
                job["revision"] = astra.commit(revision)
            if self.guard_open_files and local:
                job["guard_open_files"] = True
            with self.staging(fd, job, remote) as (tmp, stream):
                row = None
                if remote:
                    if local and self.guard_open_files:
                        current = self.probe_idle(
                            tmp, info(fd, name), local["stamp"], parent=fd, name=name
                        )
                        # A link changes ctime. Use this stamp only to
                        # detect further edits during this transfer.
                        local = dict(local, stamp=stamp(current))
                    if local and not reused:
                        retain(stream.fileno())
                    sink = Digest(stream)
                    metadata = download(sink)
                    if reused and metadata:
                        job["move_meta"] = metadata
                    stream.flush()
                    os.fsync(stream.fileno())
                    require(stream.tell() == remote["size"], "incorrect download size")
                    digest = sink.sha.hexdigest()
                    ready = os.fstat(stream.fileno())
                    require(
                        same(ready, info(tmp, "new")) and ready.st_nlink == 1
                        and ready.st_size == remote["size"],
                        "staged file changed during download",
                    )
                    # Linking/unlinking changes ctime and can mask a same-size
                    # edit with restored mtime. Preserve inode move detection,
                    # but let the next scan establish a trusted byte hash.
                    row = {"id": remote["id"], "sha": digest, "stamp": job["staged"]}
                elif local and sys.platform == "darwin":
                    retain(None)
                self.unchanged(path, local)
                if local and row and not reused and local["sha"] == row["sha"]:
                    with self.ledger.db:
                        mark = local["stamp"][:2] if self.guard_open_files else local["stamp"]
                        self.ledger.put("F" + path, dict(row, stamp=mark))
                    return False
                if remote:
                    job["incoming"] = row
                    if self.guard_open_files:
                        job["exclusive"] = True
                    if reused:
                        job["reused"] = reused
                    with self.ledger.db:
                        self.ledger.put("local", job)
                if local:
                    os.rename(name, "old", src_dir_fd=fd, dst_dir_fd=tmp)
                    os.fsync(tmp)
                    captured = info(tmp, "old")
                    if job.get("guard_open_files"):
                        captured = self.probe_idle(tmp, captured, job["previous"])
                    # A rename changes ctime. Matching size and mtime alone
                    # cannot prove the displaced bytes are still the baseline.
                    if stamp(captured)[:4] != local["stamp"][:4] or captured.st_nlink != 1:
                        raise astra.Conflict("local file changed during replacement")
                    if (not copy or self.guard_open_files) and not self.replicated(
                        path, tmp, captured, job, conflict=local if copy else None
                    ):
                        raise astra.Conflict("local file changed during replacement")
                    if not copy:
                        job["verified"] = stamp(captured)
                    if copy:
                        os.link("old", job["copy"], src_dir_fd=tmp, dst_dir_fd=fd)
                if remote:
                    current = info(tmp, "new")
                    require(current and stamp(current) == stamp(ready), "staged file changed before publication")
                if job.get("exclusive"):
                    # After publication the staging folder no longer has
                    # "new" for comparison. Keep proof of the checked old
                    # inode before consuming it. A first install has no old.
                    if job.get("verified"):
                        with self.ledger.db:
                            self.ledger.put("local", job)
                    rename_exclusive(tmp, "new", fd, name)
                elif remote:
                    os.link("new", name, src_dir_fd=tmp, dst_dir_fd=fd)
                os.fsync(fd)
                if remote and not same(ready, info(fd, name)):
                    raise astra.Conflict("local replacement changed during publication")
                self.commit_install(job, row)
        return bool(copy)


def remote_files(tree, subtree, *, dependency_root=False):
    files, protected, missing = {}, set(), set()
    if subtree:
        missing = {subtree, *ancestors(subtree)}
    for entry in tree["entries"]:
        name = entry["path"]
        if name in missing:
            require(entry["kind"] == DIR, "a subtree component is not a directory")
            missing.remove(name)
        if subtree and not name.startswith(subtree + "/"):
            continue
        path = name[len(subtree) + 1 :] if subtree else name
        if any(map(ignored, path.split("/"))):
            require(
                not excluded_dependency_path(
                    path, root=dependency_root or dependency_tree(subtree)
                ),
                "incomplete node_modules: excluded paths require a reviewed folder copy",
            )
            protected.update(ancestors(path))
            continue
        checked(path)
        require(entry["kind"] != "link", "links in the remote sync subtree are not supported")
        if entry["kind"] == DIR:
            files[path] = {"id": DIR}
        else:
            files[path] = {"id": astra.commit(entry["content_id"]), "size": entry["size"]}
    return files, protected, missing


def check_names(base, local, remote):
    aliases = {}
    for path in base.keys() | local.keys() | remote.keys():
        key = unicodedata.normalize("NFC", path).casefold()
        require(aliases.setdefault(key, path) == path, "ambiguous case or Unicode names")
        kinds = {t[path][field] == DIR for t, field in (
            (base, "id"), (local, "sha"), (remote, "id")
        ) if path in t}
        require(len(kinds) == 1, f"file/directory conflict at {path!r}, move one version aside")
    return aliases


def conflict_name(path, digest, aliases):
    parent, sep, name = path.rpartition("/")
    suffix = Path(name).suffix
    if len(suffix.encode()) > 32:
        suffix = ""
    stem = name.removesuffix(suffix)
    for index in range(1, 1001):
        label = f" (conflict {digest[:12]}" + (f"-{index}" if index > 1 else "") + ")"
        limit = 255 - len((label + suffix).encode())
        result = parent + sep + stem.encode()[:limit].decode(errors="ignore") + label + suffix
        key = unicodedata.normalize("NFC", result).casefold()
        if key not in aliases:
            aliases[key] = result
            return checked(result)
    raise astra.Error("too many conflict copies")


class Plan:
    def __init__(self, local, remote, base, max_file_bytes):
        self.aliases = check_names(base, local, remote)
        self.put, self.pull, self.remove_here, self.remove_there = set(), set(), set(), set()
        self.conflicts, self.skipped, self.dirs = set(), set(), set()
        self.deferred_conflicts, self.busy = set(), set()
        self.moves = {}
        known = {(row["sha"], row["id"]) for row in base.values()}
        files = set()
        for path in set(local) | set(remote):
            left, right, old = local.get(path), remote.get(path), base.get(path, {})
            if (left or {}).get("sha") == DIR or (right or {}).get("id") == DIR:
                if not old or left and right:
                    self.dirs.add(path)
                continue
            same_left = left and old.get("sha") == left["sha"]
            same_right = right and old.get("id") == right["id"]
            if not right and same_left:
                self.remove_here.add(path)
                continue
            if not left and same_right:
                self.remove_there.add(path)
                continue
            files.add(path)
            if left and right and (left["sha"], right["id"]) in known:
                continue
            if not right or same_right:
                self.put.add(path)
            elif max_file_bytes is not None and right["size"] > max_file_bytes:
                self.skipped.add(path)
                # No conflict copy exists until we can reconcile both versions.
                if left and not same_left:
                    self.deferred_conflicts.add(path)
            else:
                self.pull.add(path)
                if left and not same_left:
                    self.conflicts.add(path)

        # A move needs both an unchanged source and an absent destination.
        # Match by inode and digest. Copies and edited moves use ordinary uploads.
        sources = {
            (tuple(base[p]["stamp"][:2]), base[p]["sha"]): p
            for p in self.remove_there if base[p].get("stamp")
        }
        for path in sorted(self.put):
            row = local[path]
            src = sources.get((tuple(row["stamp"][:2]), row["sha"]))
            if src and path not in remote and path not in base:
                self.moves[src] = path
                self.put.remove(path)
                self.remove_there.remove(src)
        for path in files | self.dirs:
            self.dirs.update(ancestors(path))
        self.reuse = {}
        self.predecessors = {}
        self.carry = set()
        if not self.remove_here:
            return
        # A retry can see both sides of an unfinished move. Prefer its installed
        # successor, while still treating unrelated identical files as ambiguous.
        available, sources = {}, Counter()
        for path in sorted(self.remove_here):
            content = base[path]["id"]
            target = base[path].get("moved_to")
            if target in self.remove_here and base[target]["id"] == content:
                self.predecessors.setdefault(target, []).append(path)
            else:
                available[content] = path
                sources[content] += 1
        # The cap limits network downloads. A clean local source can follow a
        # peer move without downloading, even when the new name is over the cap.
        candidates = {
            p for p in self.pull | self.skipped if p not in local and remote[p]["id"] in available
        }
        destinations = Counter(remote[p]["id"] for p in candidates)
        for path in sorted(candidates):
            content = remote[path]["id"]
            if source := available.pop(content, None):
                self.reuse[path] = source
                self.skipped.discard(path)
                self.pull.add(path)
                if sources[content] == destinations[content] == 1:
                    self.carry.add(path)


class Sync:
    def __init__(self, args, folder, *, before_apply=None, batch_small=False, checkpoint=None):
        self.args = args
        self.folder = folder
        self.ledger = folder.ledger
        self.tree = None
        self.history_children = {}
        self.before_apply = before_apply
        self.batch_small = batch_small
        # A caller may raise to pause between operations. Never interrupt journal recovery.
        self.checkpoint = checkpoint if checkpoint is not None else lambda: None

    def remote(self, path):
        return astra.relative(self.args.subtree + "/" + path if self.args.subtree else path)

    def record_head(self):
        with self.ledger.db:
            self.ledger.put("trusted_head", astra.commit(self.pin))

    def recover_trusted_local(self):
        """Finish a journaled local operation without asking the remote branch."""
        job = self.ledger.get("local")
        if not job:
            return False
        trusted = self.ledger.get("trusted_head")
        if (not isinstance(trusted, str) or not astra.COMMIT.fullmatch(trusted)
                or job.get("revision") != trusted
                or self.ledger.get("binding") != self.folder.binding):
            return False
        self.folder.recover()
        return True

    def prove_ancestor(self, trusted, tip):
        if trusted == tip or (tip == getattr(self, "pin", None)
                              and trusted in self.history_children):
            return
        from_head = tip == getattr(self, "pin", None)
        seen, remaining = set(), HISTORY_LIMIT
        while remaining:
            page = min(HISTORY_PAGE, remaining)
            log = self.api.json(f"log?ref={tip}&limit={page}").get("commits")
            if not isinstance(log, list) or not log or len(log) > page:
                raise HistoryChanged(HISTORY_UNPROVEN)
            found = False
            for row in log:
                if not isinstance(row, dict) or row.get("id") != tip or tip in seen:
                    raise HistoryChanged(HISTORY_UNPROVEN)
                seen.add(tip)
                parents = row.get("parents")
                if not isinstance(parents, list) or not 0 <= len(parents) <= 2 or any(
                    not isinstance(parent, str) or not astra.COMMIT.fullmatch(parent)
                    for parent in parents
                ):
                    raise HistoryChanged(HISTORY_UNPROVEN)
                remaining -= 1
                if not parents:
                    if found:
                        return
                    raise HistoryChanged(HISTORY_CHANGED)
                if from_head and isinstance(row.get("message"), str):
                    self.history_children[parents[0]] = row
                tip = parents[0]
                if tip == trusted:
                    found = True
            if found:
                return
            if len(log) < page:
                raise HistoryChanged(HISTORY_UNPROVEN)
        raise HistoryChanged(HISTORY_UNPROVEN)

    def check_history(self):
        trusted = self.ledger.get("trusted_head")
        if trusted is None:
            # Tracked rows from an older app have no durable branch witness.
            # Equal content cannot prove that a restored ref kept its history.
            if self.ledger.get("binding") is not None:
                if (self.ledger.get("local") is not None or self.ledger.rows("U")
                        or self.ledger.rows("F")):
                    raise HistoryChanged(HISTORY_LEGACY)
            self.record_head()
            return False
        if not isinstance(trusted, str) or not astra.COMMIT.fullmatch(trusted):
            raise HistoryChanged("invalid trusted branch history in sync state")
        self.prove_ancestor(trusted, self.pin)
        return trusted != self.pin

    def apply(self, operations):
        def send(batch):
            self.checkpoint()
            self.mutating = True
            self.folder.check_root()
            result = self.api.json(
                "apply",
                {"branch": self.args.branch, "base": self.pin, "ops": batch, "message": MESSAGE},
                repeat=False, timeout=1260,
            )
            self.pin = astra.commit(result["commit"])
            self.record_head()

        batch, size = [], 0
        for op in operations:
            count = len(astra.encode(op)) + 1
            if len(batch) == 256 or size + count > 63 * 1024:
                send(batch)
                batch, size = [], 0
            batch.append(op)
            size += count
        if batch:
            send(batch)

    def payload(self, path, base, row):
        return {
            "branch": self.args.branch, "base": base, "path": self.remote(path),
            "sha256": row["sha"], "size": row["stamp"][2], "message": MESSAGE,
        }

    def upload_id(self, request):
        # Match Staging.begin's owner-bound ID for this flat v1 request. Persist
        # only the public receipt suffix in case the grant changes before recovery.
        owner = hashlib.sha256(self.api.token.encode("ascii")).hexdigest().encode("ascii")
        body = astra.encode(dict(sorted(request.items())))
        return hashlib.sha256(owner + b"\0" + body).hexdigest()[:32]

    def upload_history(self):
        # Share one bounded first-parent walk across all missing receipts.
        tip = self.pin
        log = self.api.json(f"log?ref={tip}&limit=64").get("commits")
        require(isinstance(log, list) and 0 < len(log) <= 64, UNCERTAIN)
        children = {}
        for child in log:
            require(isinstance(child, dict) and child.get("id") == tip
                    and isinstance(child.get("message"), str), UNCERTAIN)
            parents = child.get("parents")
            require(isinstance(parents, list) and len(parents) <= 2
                    and all(isinstance(p, str) and astra.COMMIT.fullmatch(p) for p in parents),
                    UNCERTAIN)
            if not parents:
                break
            tip = parents[0]
            require(tip != self.pin and tip not in children, UNCERTAIN)
            children[tip] = child
            self.history_children[tip] = child
        return children

    def verify_upload(self, pin, request, entry):
        # Only the immutable upload revision can vouch for its bytes. A peer
        # may since have replaced this path with a different file of equal size.
        size = request["size"]
        require(entry and entry.get("size") == size, UNCERTAIN)
        digest = hashlib.sha256(b"astra-content-v1\0")
        if size:
            digest.update(bytes.fromhex(request["sha256"]) + size.to_bytes(8, "big"))
        if digest.hexdigest() != entry["id"]:
            # A multi-chunk content_id cannot be derived from the file hash.
            require(self.args.max_file_bytes is None or size <= self.args.max_file_bytes,
                    "increase the download limit and retry to verify a pending upload")
            sink = Digest()
            self.api.read(pin, request["path"], sink, size)
            require(size and sink.sha.hexdigest() == request["sha256"], UNCERTAIN)

    def upload_receipt(self, request, upload, children):
        # A missing staging record or a 409 alone does not prove the CAS lost.
        base = request["base"]
        with contextlib.suppress(astra.Conflict):
            state = astra.position(self.api.json("uploads", request), request["size"], upload)
            if state["commit"]:
                require(state["commit"] != base, UNCERTAIN)
                return state["commit"], False
            upload = state["id"]

        if base not in children:
            if base in self.history_children:
                children.update(self.history_children)
            else:
                children.update(self.upload_history())
        child = children.get(base)
        require(child is not None, UNCERTAIN)
        marker = MESSAGE + "\n\nAstra-Upload: "
        if child["parents"] != [base] or not child["message"].startswith(marker):
            return None, False
        winner = child["message"][len(marker):]
        require(re.fullmatch("[a-f0-9]{32}", winner), UNCERTAIN)
        # Older ledgers lack the ID. The current grant can prove a match,
        # but might have replaced the grant used by the original writer.
        if upload is None:
            require(winner == self.upload_id(request), UNCERTAIN)
        elif winner != upload:
            return None, False
        return child["id"], True

    def recover_uploads(self, remote):
        children = {}
        for path, pending in self.ledger.rows("U").items():
            base, row = pending["base"], pending["row"]
            request = self.payload(path, base, row)
            if base == self.pin:
                # A lost publish acknowledgement may have created a child
                # which a restored ref no longer points to. Ask staging
                # before discarding the pending witness.
                with contextlib.suppress(astra.Conflict):
                    state = astra.position(
                        self.api.json("uploads", request), request["size"], pending.get("id")
                    )
                    if state["commit"]:
                        raise HistoryChanged(HISTORY_CHANGED)
                receipt, historical = None, False
            else:
                receipt, historical = self.upload_receipt(request, pending.get("id"), children)
            if pending.get("commit_attempted") and not receipt:
                raise HistoryChanged(HISTORY_UNPROVEN)
            if receipt:
                self.prove_ancestor(receipt, self.pin)
                published = remote
                if receipt != self.pin:
                    published = remote_files(
                        self.api.tree(receipt), self.args.subtree,
                        dependency_root=self.folder.dependency_root,
                    )[0]
                if historical:
                    self.verify_upload(receipt, request, published.get(path))
            with self.ledger.db:
                if receipt:
                    self.remember(path, row, published[path])
                self.ledger.put("U" + path, None)

    def remember(self, path, row, entry):
        require(
            row["sha"] == DIR and entry["id"] == DIR
            or row["sha"] != DIR and row["stamp"][2] == entry.get("size"),
            "published file does not match the expected metadata",
        )
        self.ledger.put("F" + path, dict(row, id=entry["id"]))

    def check_upload(self, path, row):
        self.checkpoint()
        self.folder.unchanged(path, row)

    def publish(self, paths, local):
        if not paths:
            return
        # A long render can occupy several upload blocks while an unrelated
        # project edit waits. Publish files that fit in one block first.
        for path in sorted(paths, key=lambda p: (local[p]["stamp"][2] > astra.BLOCK, p)):
            row = local[path]
            payload = self.payload(path, self.pin, row)
            self.check_upload(path, row)
            with contextlib.ExitStack() as stack:
                try:
                    fd = stack.enter_context(self.folder.parent(path))
                    name = path.rpartition("/")[2]
                    source = stack.enter_context(astra.regular(name, directory=fd))
                except FileNotFoundError:
                    # A save may have moved the path since unchanged(). Only
                    # replan a confirmed change, never an unrelated I/O error.
                    self.folder.unchanged(path, row)
                    raise
                actual = os.fstat(source.fileno())
                require(
                    actual.st_dev == row["stamp"][0] and actual.st_uid == os.geteuid()
                    and actual.st_nlink <= 1 and not same(actual, self.api.token_stat),
                    "unsafe upload source",
                )
                if actual.st_nlink == 0 or stamp(actual) != row["stamp"]:
                    raise astra.Conflict("local file changed before upload, rescanning")
                with self.ledger.db:
                    self.ledger.put("U" + path, {
                        "base": self.pin, "row": row, "id": self.upload_id(payload),
                    })

                def mark_commit_attempt():
                    with self.ledger.db:
                        pending = self.ledger.get("U" + path)
                        require(pending and pending["base"] == self.pin, UNCERTAIN)
                        self.ledger.put("U" + path, dict(pending, commit_attempted=True))

                self.mutating = True
                self.pin = astra.transfer(
                    self.api, Source(source, row["stamp"]), payload,
                    lambda path=path, row=row: self.check_upload(path, row),
                    mark_commit_attempt,
                )
                self.record_head()
        # All writes form one conditional chain. One pinned tree is enough to
        # learn every new content_id, even if a peer has since moved the branch.
        self.tree = self.api.tree(self.pin)
        published = remote_files(
            self.tree, self.args.subtree, dependency_root=self.folder.dependency_root
        )[0]
        with self.ledger.db:
            for path in paths:
                self.remember(path, local[path], published[path])
                self.ledger.put("U" + path, None)

    def reverse_moves(self, plan, local, remote, base):
        # A peer restored A while A and its installed successor B both exist.
        # Compare both copies with their shared metadata before retiring either.
        restore = {}
        if sys.platform != "darwin" or not plan.remove_here:
            return restore
        used = set(plan.reuse.values())
        for path, old in base.items():
            source = old.get("moved_to")
            if (source not in plan.remove_here or path not in local or path not in remote
                    or remote[path]["id"] != old["id"] or base[source]["id"] != old["id"]):
                continue
            there = self.folder.move_metadata(source, local[source])
            if path in plan.put:
                # Publishing an edit to A will clear A's move record. Guard B
                # through a busy retry without claiming A still has B's bytes.
                require(
                    source not in used and there == old.get("move_meta")
                    and local[source]["stamp"][:2] == base[source]["stamp"][:2],
                    "conflicting local edits after a reverted move, keep both files for review",
                )
                self.ledger.put("F" + source, dict(base[source], move_meta=there))
                used.add(source)
                continue
            require(local[path]["sha"] == old["sha"], "changed move baseline")
            here = self.folder.move_metadata(path, local[path])
            if here == there or there == old.get("move_meta"):
                # Even without a replacement, cleanup of B can be interrupted.
                # Switch its provenance in the same transaction that accepts A.
                if source not in used:
                    self.ledger.put("F" + source, dict(base[source], moved_to=path, move_meta=there))
                    used.add(source)
                continue
            require(
                here == old.get("move_meta") and source not in used
                and all(local[p]["stamp"][:2] == base[p]["stamp"][:2] for p in (path, source)),
                "conflicting local metadata after a reverted move, keep both files for review",
            )
            restore[path] = source
            used.add(source)
        return restore

    def fetch(self, path, local, remote, plan, *, batch=None, restore=None):
        source = restore or plan.reuse.get(path)

        def download(stream):
            metadata = None
            if source:
                self.folder.unchanged(source, local[source])
                with self.folder.parent(source) as fd, astra.regular(
                    source.rpartition("/")[2], directory=fd
                ) as inp:
                    require(stamp(os.fstat(inp.fileno())) == local[source]["stamp"], "changed move")
                    if restore or path in plan.carry:
                        metadata = local_metadata(inp.fileno(), stream.output.fileno(), source, snapshot=True)
                    shutil.copyfileobj(inp, stream, astra.BLOCK)
                self.folder.unchanged(source, local[source])
                require(stream.sha.hexdigest() == local[source]["sha"], "changed move contents")
            else:
                size = remote[path]["size"]
                require(
                    self.args.max_file_bytes is None or size <= self.args.max_file_bytes,
                    "download exceeds sync limit",
                )
                name = self.remote(path)
                data = batch.pop(name, None) if batch else None
                if data is None:
                    self.api.read(self.pin, name, stream, size)
                else:
                    require(stream.write(data) == len(data), "short local write")
            # A pause during a download must precede displacement of the local file.
            self.checkpoint()
            return metadata

        copy = None
        if path in plan.conflicts:
            copy = conflict_name(path, local[path]["sha"], plan.aliases)
            self.remote(copy)
        # Point any earlier leftovers directly at the new copy. The intermediate
        # name might be cleaned up before its predecessors on the next restart.
        reused = [source, *plan.predecessors.get(source, ())] if source else None
        if self.folder.install(path, local.get(path), remote[path], download, copy,
                               reused=reused, revision=self.pin):
            with self.folder.parent(copy) as fd:
                saved = info(fd, copy.rpartition("/")[2])
            require(
                saved and stamp(saved)[:4] == local[path]["stamp"][:4], "conflict copy changed"
            )
            local[copy] = dict(local[path], stamp=stamp(saved))
            plan.put.add(copy)
            self.copies.add(copy)

    def reconcile(self, *, probe=False):
        grant = self.api.json("access")
        subtree, branch = self.args.subtree, self.args.branch
        scope = grant["subtree"]
        require(
            grant["branch"] in ("*", branch)
            and (scope is None or subtree == scope or subtree.startswith(scope + "/")),
            "select a writable branch and subtree within this token's grant",
        )
        if self.tree is None or self.tree["commit"] != self.api.head(branch):
            self.tree = self.api.tree(branch)
        elif probe:
            # Granted scope and the branch head still match. No mutations
            # are allowed on this path, so no second head check is needed.
            return None
        self.pin = self.tree["commit"]
        remote, guarded_remote, missing = remote_files(
            self.tree, subtree, dependency_root=self.folder.dependency_root
        )
        self.history_children.clear()
        advance_head = self.check_history()
        self.folder.recover()
        if advance_head:
            self.record_head()
        self.checkpoint()
        self.recover_uploads(remote)
        base = self.ledger.rows("F")
        local, guarded_local = self.folder.scan(base, self.api.token_stat)
        # A leftover source disappearing finishes the local move. It cannot
        # authorize deleting or overwriting a peer's later reuse of that name.
        absent = base.keys() - local.keys()
        retired = {p for p in absent if base[p].get("moved_to")}
        for path in retired:
            del base[path]
        plan = Plan(local, remote, base, self.args.max_file_bytes)
        # Never interpret the absence of an unhydrated file as a deletion.
        local_dirs = {p for p, row in local.items() if row["sha"] == DIR}
        remote_dirs = {p for p, row in remote.items() if row["id"] == DIR}
        make_here = plan.dirs - local_dirs
        make_there = plan.dirs - remote_dirs
        empty_here = local_dirs - plan.dirs - guarded_local
        empty_there = remote_dirs - plan.dirs - guarded_remote
        if self.before_apply:
            # Only a one-to-one move carries the original's local metadata.
            # Byte reuse among duplicates does not make a deletion harmless.
            carried = {plan.reuse[path] for path in plan.carry}
            plan.deletes_here = sorted((plan.remove_here - carried) | empty_here)
            plan.delete_rows = {p: local[p] for p in plan.remove_here | empty_here}
            plan.deletes_there = sorted(plan.remove_there | empty_there)
            self.before_apply(self.pin, plan, remote, missing)
        pulls = sorted(plan.pull)
        batch = {}
        if self.ledger.get("binding") is None:
            require(
                self.folder.allow_import or not local, "review files before using --import-existing"
            )
            # Verify before binding or installing anything. No batch survives
            # a retry, and subsequent syncs use the ordinary reconciliation path.
            if self.batch_small and not local and grant.get("batch_small") is True:
                candidates = ((self.remote(p), remote[p]["size"], remote[p]["id"]) for p in pulls)
                batch = self.api.read_small(self.pin, candidates)
            with self.ledger.db:
                self.ledger.put("binding", self.folder.binding)

        matched = (local.keys() & remote.keys()) - plan.put - plan.pull - plan.skipped
        with self.ledger.db:
            restore = self.reverse_moves(plan, local, remote, base)
            for path in retired | (absent - remote.keys()):
                self.ledger.put("F" + path, None)
            for path in matched:
                if path not in restore and base.get(path) != dict(local[path], id=remote[path]["id"]):
                    self.remember(path, local[path], remote[path])

        def defer_removal(path):
            if path not in plan.reuse.values():  # a completed move already excludes its source
                plan.remove_here.remove(path)
            plan.skipped.add(path)
            plan.busy.add(path)
            empty_here.difference_update(ancestors(path))

        for path in sorted(make_here):
            self.checkpoint()
            local[path] = self.folder.mkdir(path)
        for path, source in sorted(restore.items()):
            self.checkpoint()
            try:
                self.fetch(path, local, remote, plan, restore=source)
            except _FileBusy:
                if self.ledger.get("local") is not None:
                    raise
                # A is still open. Keep B and its approval pending until A
                # has the verified copy, without stalling unrelated transfers.
                defer_removal(source)
        for path in pulls:
            self.checkpoint()
            try:
                self.fetch(path, local, remote, plan, batch=batch)
            except _FileBusy:
                # A busy final unlink can leave a live journal. It must be
                # recovered before the next install can claim the same slot.
                if self.ledger.get("local") is not None:
                    raise
                plan.pull.remove(path)
                plan.skipped.add(path)
                plan.busy.add(path)
                if path in plan.conflicts:
                    plan.deferred_conflicts.add(path)

        # A metadata move is conditional on the same tree as our comparison.
        # Create all missing parents explicitly and delete empty folders last.
        create = {self.remote(p) for p in make_there}
        if create or plan.put or plan.moves:
            create.update(missing)
        require(
            not scope or all(p == scope or p.startswith(scope + "/") for p in create),
            "create parents above the grant root before syncing",
        )
        operations = [{"op": "mkdir", "path": path} for path in sorted(create)]
        for old, new in plan.moves.items():
            self.folder.unchanged(old, None)
            self.folder.unchanged(new, local[new])
            operations.append({"op": "rename", "path": self.remote(old), "to": self.remote(new)})
        self.apply(operations)
        with self.ledger.db:
            for path in make_here | make_there:
                self.remember(path, local[path], {"id": DIR})
            for old, new in plan.moves.items():
                self.remember(new, local[new], remote[old])
                self.ledger.put("F" + old, None)

        self.publish(plan.put, local)
        removals = sorted(plan.remove_there) + sorted(empty_there, reverse=True)
        for path in removals:
            self.folder.unchanged(path, None)
        self.apply({"op": "delete", "path": self.remote(p)} for p in removals)
        with self.ledger.db:
            for path in removals:
                self.ledger.put("F" + path, None)
        if self.api.head(branch) != self.pin:
            raise astra.Conflict("branch advanced during synchronization")
        for path in sorted(plan.remove_here):
            self.checkpoint()
            try:
                self.folder.install(path, local[path], revision=self.pin)
            except _FileBusy:
                if self.ledger.get("local") is not None:
                    raise
                defer_removal(path)
        for path in sorted(empty_here, reverse=True):
            self.checkpoint()
            self.folder.rmdir(path, local[path])
            with self.ledger.db:
                self.ledger.put("F" + path, None)
        self.record_head()
        return {
            "branch": branch, "commit": self.pin, "uploaded": len(plan.put),
            "downloaded": len(plan.pull) - len(plan.reuse),
            "renamed": len(plan.moves) + len(plan.reuse),
            "deleted_local": len(plan.remove_here) - len(plan.reuse) + len(empty_here),
            "deleted_remote": len(removals), "created_local_dirs": len(make_here),
            "created_remote_dirs": len(create), "conflicts": sorted(self.copies),
            "skipped": sorted(plan.skipped), "deferred_conflicts": sorted(plan.deferred_conflicts),
            **({"busy": sorted(plan.busy)} if plan.busy else {}),
        }

    def _can_probe(self):
        # A retry, an incomplete local install or an outstanding upload must
        # run all recovery and reconciliation even if the branch is unchanged.
        return (self.tree is not None and self.tree["commit"] == self.pin
                and self.ledger.get("local") is None and not self.ledger.rows("U"))

    def once(self, api, *, probe=False):
        """A bounded idle poll may return None instead of scanning local files."""
        self.api = api
        self.copies = set()
        for attempt in range(4):
            self.mutating = False
            self.folder.check_root()
            probe = probe and attempt == 0 and self._can_probe()
            try:
                # A revision-bound journal was authorized while that head was
                # durably trusted. Completing it is safe during an outage; the
                # next remote pass still fences a restored or diverged branch.
                self.recover_trusted_local()
                if self.ledger.get("local") is None:
                    self.checkpoint()
                return self.reconcile(probe=probe)
            except (astra.Conflict, astra.Interrupted, FileExistsError) as exc:
                if attempt == 3 or isinstance(exc, astra.Interrupted) and not self.mutating:
                    raise
                self.tree = None
                time.sleep(0.1 * 2**attempt)


def arguments(argv):
    state = Path(os.getenv("XDG_STATE_HOME") or Path.home() / ".local/state") / "astra-sync"
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("directory", type=Path)
    parser.add_argument("-b", "--branch", default=os.getenv("ASTRA_BRANCH", "main"))
    parser.add_argument("--subtree", default="", help="remote directory mapped to the local root")
    parser.add_argument("--once", action="store_true", help="perform one reconciliation and exit")
    parser.add_argument("--interval", type=int, default=5, help="poll interval in seconds")
    parser.add_argument("--import-existing", action="store_true", help="allow first import")
    parser.add_argument("--max-file-bytes", type=int, help="defer larger remote files")
    parser.add_argument(
        "--state-dir", type=Path, default=os.getenv("ASTRA_SYNC_STATE_DIR") or state,
        help="private state outside the sync folder",
    )
    args = parser.parse_args(argv)
    astra.branch(args.branch)
    if args.subtree:
        checked(args.subtree)
    require(1 <= args.interval <= 86400, "choose an interval between 1 and 86400 seconds")
    require(args.max_file_bytes is None or astra.number(args.max_file_bytes), "invalid byte limit")
    return args


def main(argv=None):
    try:
        args = arguments(argv)
        url = os.getenv("ASTRA_URL")
        parts = astra.endpoint(url)
        with workspace(args, f"{parts.scheme}://{parts.netloc}") as folder:
            sync = Sync(args, folder)
            delay = args.interval
            while True:
                try:
                    with contextlib.closing(
                        astra.Gateway(url, os.getenv("ASTRA_TOKEN_FILE"))
                    ) as api:
                        result = sync.once(api)
                    print(json.dumps(result, separators=(",", ":")), flush=True)
                    delay = args.interval
                except (astra.Conflict, astra.Interrupted) as exc:
                    if args.once:
                        raise
                    print(f"astra-sync: {exc}, retrying in {delay}s", file=sys.stderr, flush=True)
                    time.sleep(delay)
                    delay = min(60, delay * 2)
                    continue
                if args.once:
                    return 0
                time.sleep(args.interval)
    except (astra.Error, OSError, sqlite3.Error) as exc:
        print(f"astra-sync: {exc}", file=sys.stderr)
        return 3 if isinstance(exc, astra.Conflict) else 1
    except (ValueError, TypeError, KeyError, RecursionError, OverflowError):
        print("astra-sync: invalid URL, state or gateway response", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
