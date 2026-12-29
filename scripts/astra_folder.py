#!/usr/bin/env python3
"""Import one reviewed directory into an existing Astra branch without deleting anything."""

from __future__ import annotations

import argparse
import contextlib
import ctypes
import errno
import hashlib
import json
import os
import secrets
import signal
import socketserver
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
from collections import Counter, defaultdict
from pathlib import Path

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from reference.driftfs.cache import Corrupt, digest
from reference.driftfs.chunk import chunks
from reference.driftfs.layout import (
    FRAME,
    Packer,
    check_target,
    check_tree,
    encode,
    uploads,
)
from reference.driftfs.repo import Repo
from reference.driftfs.snapshot import parallel
from reference.driftfs.store import Conflict, LocalStore, Missing, S3Store
from scripts import astra


class FolderError(Exception):
    """Only fixed, credential-free messages from this module may be shown in the app."""


_CHANGED = "The source changed. Pause writers and scan the folder again."
_EXISTS = "Choose a new destination. Astra never overwrites an existing folder."
_LINK = "A link could escape this folder. Select a common parent or remove the external link."
_PRIVATE = "Keep the folder separate from Astra's store, cache and private settings."
_HARD_LINK = (
    "A hard link has another name outside this folder. "
    "Choose a self-contained folder or make an independent copy of the reviewed files."
)
_INVALID = "Invalid folder request. Check the branch, revision and relative workspace path."
_FAILED = "Folder operation failed. Check storage access and the branch head before retrying."
_FIELDS = {
    "plan": {"source", "branch"},
    "import": {"source", "branch", "base", "manifest"},
    "verify": {"source", "revision"},
    "restore": {"destination", "revision"},
}


def _fold(path):
    return unicodedata.normalize("NFD", path.casefold())


def _absolute(raw):
    if not isinstance(raw, str) or not raw.startswith("/") or "\0" in raw:
        raise FolderError("Choose an absolute local folder path.")
    if any(p in ("", ".", "..") for p in raw[1:].split("/")):
        raise FolderError("Choose a folder below the filesystem root without dot components.")
    if sys.platform == "darwin" and raw.split("/")[1] in {"var", "tmp", "etc"}:
        # macOS returns /var/folders/... for its own temp directory.
        raw = "/private" + raw
    return Path(raw)


def _separate(local, roots):
    path = _fold(str(local)) + "/"
    for root in roots:
        if root:
            private = _fold(str(Path(root).resolve())).rstrip("/") + "/"
            if path.startswith(private) or private.startswith(path):
                raise FolderError(_PRIVATE)


@contextlib.contextmanager
def _dir(path, parent=None):
    """Pass each component separately. O_NOFOLLOW only protects the final component."""
    fd = os.open("/", astra.DIRECTORY) if parent is None else os.dup(parent)
    try:
        for part in Path(path).parts:
            if part == "/":
                continue
            child = os.open(part, astra.DIRECTORY, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


class _Progress:
    def __init__(self, callback, phase):
        self.callback = callback
        self.counts = {"phase": phase, "files": 0, "bytes": 0}
        self.next = 0
        self.send()

    def send(self, *, size=0, files=0, done=False):
        self.counts["bytes"] += size
        self.counts["files"] += files
        if self.callback and (done or time.monotonic() >= self.next):
            self.callback(dict(self.counts))
            self.next = time.monotonic() + 0.2


def _target(target, rel):
    try:
        check_target(target, rel)
        if len(target.encode()) > 4095:
            raise ValueError()
    except ValueError:
        raise FolderError(_LINK) from None


def _signature(info):
    return (
        info.st_dev,
        info.st_ino,
        info.st_nlink,
        info.st_mode,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
    )


def _mac_metadata():
    """Read ACL presence and fork length in one no-follow lookup per entry."""
    unavailable = "Cannot check Mac permissions and resource forks. Check access and retry."
    try:
        lookup = ctypes.CDLL(None).getattrlistat
    except (AttributeError, OSError):
        raise FolderError(unavailable) from None
    lookup.argtypes = (
        ctypes.c_int, ctypes.c_char_p, ctypes.c_void_p, ctypes.c_void_p,
        ctypes.c_size_t, ctypes.c_ulong,
    )
    # Darwin sys/attr.h. Fixed-size attrlist requests never fetch the fork data.
    common = 0x00400000 | 0x02000000  # ATTR_CMN_EXTENDED_SECURITY | ATTR_CMN_FILEID
    masks = (0, 0x1000)  # ATTR_FILE_RSRCLENGTH only for regular files
    requests = [struct.pack("=HH5I", 5, 0, common, 0, 0, mask, 0) for mask in masks]
    buffer = ctypes.create_string_buffer(8192)  # ATTR_MAX_BUFFER
    header = struct.Struct("=IiIQ")  # byte count, ACL attrreference_t, file ID
    fork = struct.Struct("=q")

    def check(parent, name, info):
        regular = stat.S_ISREG(info.st_mode)
        options = 1  # FSOPT_NOFOLLOW
        if lookup(parent, os.fsencode(name or "."), requests[regular], buffer, len(buffer), options):
            raise FolderError(unavailable)
        size, _, acl_size, inode = header.unpack_from(buffer)
        minimum = header.size + (fork.size if regular else 0)
        if not minimum <= size <= len(buffer):
            raise FolderError(unavailable)
        if inode != info.st_ino:
            raise FolderError(_CHANGED)
        if acl_size:
            raise FolderError(
                "This folder contains an access control list (ACL). "
                "Use a backup that preserves Mac permissions."
            )
        if regular and fork.unpack_from(buffer, header.size)[0]:
            raise FolderError(
                "This folder contains a resource fork. "
                "Keep your original and use a backup that preserves Mac resource forks."
            )

    return check


def _scan(local, path, report=None, *, reviewed=None, packer=None):
    """Inventory every name before reading file data, then pin each pass to that inventory."""
    if report is not None and reviewed is None:
        reviewed = _scan(local, path)
    check_metadata = _mac_metadata() if report is None and sys.platform == "darwin" else None
    hard_links = Counter()
    rows = {}
    signatures = {}
    names = set()

    def visit(rel, fd, info):
        name = rel.rpartition("/")[2]
        absolute = path + "/" + rel if rel else path
        astra.relative(absolute)
        key = _fold(rel)
        if key in names:
            raise FolderError("The folder contains names that collide on a Mac.")
        names.add(key)
        signatures[rel] = _signature(info)
        if reviewed is not None and signatures[rel] != reviewed[1].get(rel):
            raise FolderError(_CHANGED)
        if info.st_mode & 0o7000:
            raise FolderError("Special permission bits are unsupported. Choose a different folder.")
        if check_metadata is not None:
            check_metadata(fd, name, info)
        # Private roots are path-based. A regular file can have names on both sides.
        if not stat.S_ISDIR(info.st_mode) and info.st_nlink != 1:
            if not info.st_ino:
                raise FolderError(_HARD_LINK)
            hard_links[info.st_dev, info.st_ino, info.st_nlink] += 1
        row = rows[rel] = {"mode": info.st_mode & 0o777, "mtime": info.st_mtime_ns}
        if stat.S_ISDIR(info.st_mode):
            row["kind"] = "dir"
            with _dir(name, fd) as directory:
                if _signature(os.fstat(directory)) != signatures[rel]:
                    raise FolderError(_CHANGED)
                for child in sorted(os.listdir(directory)):
                    child_info = os.stat(child, dir_fd=directory, follow_symlinks=False)
                    if child_info.st_dev != info.st_dev:
                        raise FolderError("Choose one folder without nested mounts.")
                    visit(rel + "/" + child if rel else child, directory, child_info)
                if _signature(os.fstat(directory)) != signatures[rel]:
                    raise FolderError(_CHANGED)
        elif stat.S_ISLNK(info.st_mode):
            target = os.readlink(name, dir_fd=fd)
            _target(target, rel)
            row.update(kind="link", target=target)
        elif stat.S_ISREG(info.st_mode):
            row.update(kind="file", size=info.st_size, chunks=[])
            if report is None:
                return
            with astra.regular(name, directory=fd) as stream:
                if _signature(os.fstat(stream.fileno())) != signatures[rel]:
                    raise FolderError(_CHANGED)
                if packer is None:
                    for block in chunks(stream):
                        row["chunks"].append([digest(block), len(block)])
                        report.send(size=len(block))
                else:
                    for chunk_id, length in reviewed[0][rel]["chunks"]:
                        block = stream.read(length)
                        if len(block) != length or digest(block) != chunk_id:
                            raise FolderError(_CHANGED)
                        row["chunks"].append(packer.add(block))
                        report.send(size=length)
                if (
                    sum(c[1] for c in row["chunks"]) != info.st_size
                    or stream.read(1)
                    or _signature(os.fstat(stream.fileno())) != signatures[rel]
                ):
                    raise FolderError(_CHANGED)
            report.send(files=1)
        else:
            raise FolderError("The folder contains a socket, device or other unsupported file.")

    with _dir(local) as root:
        visit("", root, os.fstat(root))
    if any(count != links for (_, _, links), count in hard_links.items()):
        raise FolderError(_HARD_LINK)
    if reviewed is not None and signatures != reviewed[1]:
        raise FolderError(_CHANGED)
    if report:
        report.send(done=True)
    return rows, signatures


def _totals(rows):
    kinds = Counter(row["kind"] for row in rows.values())
    return dict(
        files=kinds["file"],
        directories=kinds["dir"],
        links=kinds["link"],
        bytes=sum(row.get("size", 0) for row in rows.values()),
    )


def _summary(path, rows):
    """Logical tree identity remains independent of timestamps and pack placement."""
    h = hashlib.sha256(encode(["astra-folder-v1", path]))
    for rel in sorted(rows):
        row = rows[rel]
        kind = row["kind"]
        if kind == "file":
            value = [row["mode"], row["size"], [c[:2] for c in row["chunks"]]]
        elif kind == "dir":
            value = row["mode"]
        else:
            value = row["target"]
        h.update(encode([rel, kind, value]))
    return dict(path=path, manifest=h.hexdigest(), **_totals(rows))


def _reserve(entries, path):
    """Reserve new workspace ancestors, with no aliases or link traversal."""
    rows = dict(entries)
    folded = Counter(_fold(name) for name in rows)
    parts = path.split("/")
    for i in range(1, len(parts) + 1):
        name = "/".join(parts[:i])
        matches = folded[_fold(name)]
        if matches:
            if matches > 1 or i == len(parts) or rows.get(name, {}).get("kind") != "dir":
                raise FolderError(_EXISTS)
        elif i < len(parts):
            rows[name] = {"kind": "dir", "mode": 0o755, "mtime": time.time_ns()}
    return rows


def _project(entries, path):
    if entries.get(path, {}).get("kind") != "dir":
        raise FolderError("Choose an existing workspace folder at the selected revision.")
    rows = {"": entries[path]}
    prefix = path + "/"
    names = set()
    for name, row in entries.items():
        if name.startswith(prefix):
            astra.relative(name)
            rel = name[len(prefix) :]
            if _fold(rel) in names:
                raise FolderError("The folder contains names that collide on a Mac.")
            names.add(_fold(rel))
            if row["kind"] == "link":
                # A valid branch-relative link can escape a smaller restore selection.
                _target(row["target"], rel)
            rows[rel] = row
    check_tree(rows)
    return rows


def _pack_data(repo, rows, report, root=None):
    """Read and verify each distinct selected pack once, with bounded parallelism."""
    jobs = defaultdict(list)
    remaining = {}
    for rel, row in rows.items():
        if row["kind"] != "file":
            continue
        remaining[rel] = len(row["chunks"])
        if not remaining[rel]:
            report.send(files=1)
        offset = 0
        for loc in row["chunks"]:
            jobs[loc[2]].append((rel, offset, loc))
            offset += loc[1]

    def fetch(pack):
        return jobs[pack], repo.origin("packs", pack)

    for work, data in parallel(repo.workers, fetch, jobs):
        for rel, offset, (chunk_id, n, _, start, total, frames) in work:
            piece = memoryview(data)[start : start + n]
            if len(data) != total or digest(piece) != chunk_id:
                raise Corrupt("bad pack locator")
            for i, expected in enumerate(frames):
                if digest(piece[i * FRAME : (i + 1) * FRAME]) != expected:
                    raise Corrupt("bad frame")
            if root is not None:
                parent, _, name = rel.rpartition("/")
                with _dir(parent, root) as fd:
                    out = os.open(name, os.O_WRONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
                    try:
                        info = os.fstat(out)
                        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                            raise FolderError(_CHANGED)
                        if os.pwrite(out, piece, offset) != n:
                            raise OSError("short restore write")
                    finally:
                        os.close(out)
            remaining[rel] -= 1
            report.send(size=n, files=int(not remaining[rel]))
    report.send(done=True)


def _exclusive(stage, parent, target):
    libc = ctypes.CDLL(None, use_errno=True)
    if sys.platform == "darwin":
        rename, flag = libc.renameatx_np, 0x4  # RENAME_EXCL
    elif sys.platform == "linux":
        rename, flag = libc.renameat2, 1  # RENAME_NOREPLACE
    else:
        raise FolderError("A safe restore requires macOS or Linux with exclusive rename.")
    if rename(stage, b"payload", parent, os.fsencode(target), flag):
        code = ctypes.get_errno()
        if code in (errno.EEXIST, errno.ENOTEMPTY):
            raise FolderError(_EXISTS)
        raise OSError(code, os.strerror(code))


def _clear(fd):
    """Only used on our private, unpublished staging directory."""
    os.fchmod(fd, 0o700)
    for name in os.listdir(fd):
        if stat.S_ISDIR(os.stat(name, dir_fd=fd, follow_symlinks=False).st_mode):
            with _dir(name, fd) as child:
                _clear(child)
            os.rmdir(name, dir_fd=fd)
        else:
            os.unlink(name, dir_fd=fd)


def _metadata(fd, row):
    os.fchmod(fd, row["mode"])
    os.utime(fd, ns=(row["mtime"], row["mtime"]))
    os.fsync(fd)


def _materialize(repo, rows, root, progress):
    # Nothing inside the stage is a symlink until the data has been verified.
    for rel in sorted(rows):
        if not rel or rows[rel]["kind"] == "link":
            continue
        folder, _, name = rel.rpartition("/")
        with _dir(folder, root) as fd:
            if rows[rel]["kind"] == "dir":
                os.mkdir(name, 0o700, dir_fd=fd)
            else:
                flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW
                os.close(os.open(name, flags, 0o600, dir_fd=fd))
    _pack_data(repo, rows, _Progress(progress, "restore"), root)
    for rel, row in rows.items():
        if row["kind"] != "file":
            continue
        folder, _, name = rel.rpartition("/")
        with _dir(folder, root) as fd, astra.regular(name, directory=fd) as stream:
            if os.fstat(stream.fileno()).st_nlink != 1:
                raise FolderError(_CHANGED)
            for chunk_id, n, *_ in row["chunks"]:
                if digest(stream.read(n)) != chunk_id:
                    raise Corrupt("bad restored file")
            if stream.read(1):
                raise Corrupt("restored length mismatch")
            _metadata(stream.fileno(), row)
    for rel, row in rows.items():
        if row["kind"] == "link":
            folder, _, name = rel.rpartition("/")
            with _dir(folder, root) as fd:
                os.symlink(row["target"], name, dir_fd=fd)
                os.utime(name, ns=(row["mtime"], row["mtime"]), dir_fd=fd, follow_symlinks=False)
    for rel in sorted(rows, reverse=True):
        if rows[rel]["kind"] == "dir":
            with _dir(rel, root) as fd:
                _metadata(fd, rows[rel])


def _check_cancelled(cancelled):
    if cancelled and cancelled():
        raise FolderError("Folder operation cancelled. Refresh before retrying.")


def _native_command(binary, store, args, cancelled, *, stage_socket=None):
    """Run only the supplied app binary. Neither SDK settings nor diagnostics cross the UI."""
    if not isinstance(binary, Path) or not binary.is_absolute():
        raise FolderError(_FAILED)
    if isinstance(store, S3Store):
        # The parent owns the SDK. Only the private socket reaches Blood.
        # An absent socket must never activate a standalone S3 worker.
        if not os.environ.get("ASTRA_R2_SOCKET"):
            raise FolderError(_FAILED)
        env = {k: os.environ[k] for k in ("PATH", "ASTRA_R2_SOCKET")}
        uri = f"s3://{store.bucket}/{store.prefix}"
    elif isinstance(store, LocalStore):
        env = {}
        uri = str(store.root)
        if args[0] == "import":
            # A direct directory import would publish without consulting the
            # desktop's cancellation flag. Let the helper own the sole ref write.
            if not stage_socket:
                raise FolderError(_FAILED)
            uri = "s3://astra-local/stage"
            env = {"ASTRA_R2_SOCKET": stage_socket}
    else:
        raise FolderError(_FAILED)
    _check_cancelled(cancelled)
    proc = subprocess.run(
        [binary, "--store", uri, *args],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        env=env,
    )
    if proc.returncode:
        _check_cancelled(cancelled)
        if proc.returncode == 3:
            raise Conflict("branch changed")
        if proc.stderr.startswith(b"drift: source changed"):
            raise FolderError(_CHANGED)
        if args[0] == "verify-folder":
            raise FolderError("Integrity check failed. Keep your local copy.")
        raise FolderError(_FAILED)
    return proc.stdout


@contextlib.contextmanager
def _stage_local(store, branch, cancelled, packed):
    """Serve one local candidate. Keep the cancellation flag in the writer's process."""
    from store import s3_bridge

    class StagingStore(LocalStore):
        def put(self, key, value):
            _check_cancelled(cancelled)
            super().put(key, value)
            if key.startswith("packs/"):
                packed(len(value))

        def cas(self, key, expected, value):
            # The protocol already compared this branch to the reviewed base.
            # Return its candidate to the caller without modifying the ref.
            if expected is None:
                raise Conflict(key)

    def allowed(op, key):
        if key == "refs/" + branch:
            return op in ("get", "cas")
        return op in ("get", "range", "put") and key.startswith(("commits/", "pages/", "packs/"))

    class Stage(socketserver.StreamRequestHandler):
        def handle(self):
            try:
                self.connection.settimeout(5)
                if self.rfile.readline(1024) != b"s3://astra-local/stage\n":
                    return
                self.connection.settimeout(None)
                self.wfile.write(b"+")
                s3_bridge.serve_existing(candidate, self.rfile, self.wfile, allowed=allowed)
            except (OSError, EOFError, ValueError):
                # A broken or incompatible engine receives no acknowledgement.
                return

    candidate = StagingStore(store.root)
    # Local-only packages omit r2_native. Use the same native socket protocol
    # without resolving a second interpreter or exposing a directory writer.
    parent = tempfile.gettempdir()
    if len(os.fsencode(parent)) > 76:  # Darwin sockaddr_un holds 104 bytes
        parent = "/tmp"
    with tempfile.TemporaryDirectory(prefix="astra-", dir=parent) as private:
        path = os.path.join(private, "stage.sock")
        with socketserver.UnixStreamServer(path, Stage) as server:
            os.chmod(path, 0o600)
            thread = threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True)
            thread.start()
            try:
                yield path
            finally:
                server.shutdown()
                thread.join()


def _check_candidate(previous, commit, path, manifest):
    """Bind the actual proposed tree to the plan, even with a mismatched helper."""
    proposed = previous.repo.snapshot(astra.commit(commit))
    if proposed.commit["parents"] != [previous.id]:
        raise FolderError(_FAILED)

    # The prior snapshot was validated by _reserve. Equal page identities and
    # bounds require no reads. Check every row from affected pages, never packs.
    def pages(snapshot):
        return list(zip(snapshot.starts, snapshot.ids, snapshot.starts[1:] + [None]))

    old, new = pages(previous), pages(proposed)
    unchanged = set(old).intersection(new)
    added = {}
    for i, page in enumerate(new):
        if page not in unchanged:
            added.update(proposed._page(i))
    for i, page in enumerate(old):
        if page not in unchanged:
            for name, row in previous._page(i).items():
                if added.pop(name, None) != row:
                    raise FolderError(_FAILED)
    parent = path.rpartition("/")[0]
    while parent not in previous.entries:
        row = added.pop(parent, {})
        if row.get("kind") != "dir" or row.get("mode") != 0o755:
            raise FolderError(_FAILED)
        parent = parent.rpartition("/")[0]
    rows = _project(added, path)
    if len(rows) != len(added) or _summary(path, rows)["manifest"] != manifest:
        raise FolderError(_FAILED)


def _publish_local(store, branch, tag, commit, ready):
    class Publisher(LocalStore):
        def read_ref(self, key):
            # LocalStore.cas reads the tag under its publication lock. Check
            # again here in case the source changed or the user cancelled
            # while waiting for it. No progress callbacks run under the lock.
            ref = super().read_ref(key)
            ready()
            return ref

    Publisher(store.root).cas("refs/" + branch, tag, commit.encode("ascii"))


@contextlib.contextmanager
def _guard_r2(store, branch, tag, cancelled, packed, complete, ready):
    """The folder helper owns this dedicated SDK writer until its relay exits."""
    events = store._writer.meta.events
    failure = None

    def on_put(params, context, **_):
        nonlocal failure
        key = params["Key"]
        try:
            if key.startswith(store.prefix + "/packs/"):
                context["astra_pack_bytes"] = len(params["Body"])
            elif key.startswith(store.prefix + "/commits/"):
                complete()
            elif key.startswith(store.prefix + "/refs/"):
                if key != store.prefix + "/refs/" + branch or params.get("IfMatch") != tag:
                    raise Conflict("branch changed")
                ready(params["Body"].decode("ascii"))
        except (FolderError, Conflict) as exc:
            # The relay deliberately reduces exceptions to status bytes. Keep
            # only our fixed, safe errors for the thread reporting to the app.
            failure = exc
            raise

    def after_put(http_response, context, **_):
        if "astra_pack_bytes" in context and 200 <= http_response.status_code < 300:
            packed(context["astra_pack_bytes"])

    def before_send(**_):
        # Includes retries after throttling and the gap between the final ETag
        # read in s3_bridge and the conditional reference PUT.
        _check_cancelled(cancelled)

    with contextlib.ExitStack() as hooks:
        for phase, callback in (
            ("before-send", before_send),
            ("before-parameter-build", on_put),
            ("after-call", after_put),
        ):
            event = phase + ".s3.PutObject"
            events.register(event, callback)
            hooks.callback(events.unregister, event, callback)
        try:
            yield
        except FolderError:
            if failure is not None:
                raise failure from None
            raise


def _native_import(binary, store, local, path, branch, previous, tag, expected, progress, cancelled):
    # Metadata only. Keep the desktop's Unicode, permissions, links and device
    # policy. Blood performs both content passes and the final descriptor scan.
    report = _Progress(progress, "upload")
    reviewed = _scan(local, path)
    result = dict(action="import", path=path, manifest=expected, **_totals(reviewed[0]))
    finished = False
    approved = None

    def packed(size):
        # Only acknowledged immutable bytes. Reused chunks need no upload.
        sent = report.counts["bytes"]
        report.send(size=min(size, result["bytes"] - sent), done=not sent)
        _check_cancelled(cancelled)

    def complete():
        nonlocal finished
        if not finished:
            report.send(files=result["files"], size=result["bytes"] - report.counts["bytes"], done=True)
            finished = True
        _check_cancelled(cancelled)

    def ready(commit=None):
        nonlocal approved
        if not finished:
            raise FolderError(_FAILED)
        _check_cancelled(cancelled)
        if commit is not None:
            _check_candidate(previous, commit, path, expected)
            approved = commit
        _scan(local, path, reviewed=reviewed)
        _check_cancelled(cancelled)

    stage = isinstance(store, LocalStore)
    guard = (
        _stage_local(store, branch, cancelled, packed)
        if stage else _guard_r2(store, branch, tag, cancelled, packed, complete, ready)
    )
    with guard as stage_socket:
        raw = _native_command(
            binary,
            store,
            ["import", "--branch", branch, "--base", previous.id, "--manifest", expected,
             "--message", "Import folder " + path, "--", str(local), path],
            cancelled,
            stage_socket=stage_socket,
        )
    commit = astra.commit(raw.decode("ascii").strip())
    if stage:
        complete()
        _check_candidate(previous, commit, path, expected)
        _publish_local(store, branch, tag, commit, ready)
    elif approved != commit:
        raise FolderError(_FAILED)
    return dict(result, commit=commit)


def _native_verify(binary, store, local, result, progress, cancelled):
    path = result["path"]
    report = _Progress(progress, "verify")
    reviewed = _scan(local, path)
    raw = _native_command(
        binary, store, ["verify-folder", "--", result["commit"], path, str(local)], cancelled
    )
    checked = astra.decode(raw)
    if checked.get("verified") != result["commit"] or any(
        checked.get(key) != result[key] for key in ("path", "files", "directories", "links", "bytes")
    ):
        raise FolderError(_FAILED)
    _scan(local, path, reviewed=reviewed)
    report.send(files=result["files"], size=result["bytes"], done=True)
    _check_cancelled(cancelled)


def _restore(repo, rows, local, progress, cancelled):
    stage = ".astra-folder-" + secrets.token_hex(16)
    with _dir(local.parent) as parent:
        try:
            os.stat(local.name, dir_fd=parent, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            raise FolderError(_EXISTS)
        # Keep a private wrapper around the tree, even for world-writable source modes.
        os.mkdir(stage, 0o700, dir_fd=parent)
        with _dir(stage, parent) as private:
            try:
                os.mkdir("payload", 0o700, dir_fd=private)
                with _dir("payload", private) as root:
                    _materialize(repo, rows, root, progress)
                    _check_cancelled(cancelled)
                    _exclusive(private, parent, local.name)
                os.fsync(parent)
            finally:
                # Following a successful exclusive rename the wrapper is already empty.
                _clear(private)
                os.rmdir(stage, dir_fd=parent)


def _run(repo, request, progress, private_roots, cancelled, native):
    action = request.get("action") if isinstance(request, dict) else None
    if action not in _FIELDS or set(request) != _FIELDS[action] | {"action", "path"}:
        raise FolderError(_INVALID)
    path = astra.relative(request["path"])
    if _fold(path.split("/")[0]) == astra.CLONE:
        raise FolderError("Choose a destination outside the reserved .astra.json path.")
    local = _absolute(request["destination" if action == "restore" else "source"])
    store = repo.io.store
    _separate(local, (getattr(store, "root", None), repo.cache.root, *private_roots))
    # A fresh reader prevents any disk or warm RAM cache from masking lost objects.
    repo = Repo(repo.io, workers=repo.workers)
    if action in ("plan", "import"):
        branch = astra.branch(request["branch"])
        if action == "plan":
            previous = repo.snapshot(branch)
        else:
            expected = astra.commit(request["manifest"])
            previous, tag = repo._start(branch, astra.commit(request["base"]))
        entries = _reserve(previous.entries, path)
        if action == "import" and native is not None:
            return _native_import(
                native, store, local, path, branch, previous, tag, expected, progress, cancelled
            )
        reviewed = _scan(local, path, _Progress(progress, "scan"))
        result = dict(action=action, **_summary(path, reviewed[0]))
        if action == "plan":
            return dict(base=previous.id, **result)
        if result["manifest"] != expected:
            raise FolderError(_CHANGED)
        with uploads(repo.io, repo.workers) as submit:
            packer = Packer({}, submit)
            added, _ = _scan(
                local, path, _Progress(progress, "upload"), reviewed=reviewed, packer=packer
            )
            packer.flush()
        if _summary(path, added)["manifest"] != expected:
            raise FolderError(_CHANGED)
        _scan(local, path, reviewed=reviewed)
        entries.update({path + "/" + rel if rel else path: row for rel, row in added.items()})
        _check_cancelled(cancelled)
        commit = repo._finish(branch, previous, tag, entries, "Import folder " + path)
        return dict(commit=commit.id, **result)

    revision = astra.commit(request["revision"])
    rows = _project(repo.snapshot(revision).entries, path)
    result = dict(action=action, commit=revision, **_summary(path, rows))
    if action == "restore":
        _restore(repo, rows, local, progress, cancelled)
    elif native is not None:
        _native_verify(native, store, local, result, progress, cancelled)
    else:
        reviewed = _scan(local, path, _Progress(progress, "scan"))
        if _summary(path, reviewed[0])["manifest"] != result["manifest"]:
            raise FolderError("The folder and the selected revision differ. Keep your local copy.")
        _pack_data(repo, rows, _Progress(progress, "verify"))
        _scan(local, path, reviewed=reviewed)
    return result


def run(repo, request, progress=None, *, private_roots=(), cancelled=None, native=None):
    """Run one operation. The caller supplies the trusted app binary, never the request.

    R2 requires the helper's dedicated store inside r2_native.transport. Plan
    and restore always use the desktop's policy and exclusive restore path.
    """
    try:

        def report(event):
            _check_cancelled(cancelled)
            if progress:
                progress(event)

        _check_cancelled(cancelled)
        return _run(repo, request, report, private_roots, cancelled, native)
    except FolderError:
        raise
    except Conflict:
        raise FolderError("The branch changed. Refresh it and scan the folder again.") from None
    except Missing:
        raise FolderError("A stored object or branch is missing. Keep your local copy.") from None
    except Corrupt:
        raise FolderError("Integrity check failed. Keep your local copy.") from None
    except (astra.Error, TypeError, ValueError, UnicodeError):
        raise FolderError(_INVALID) from None
    except (NotADirectoryError, PermissionError):
        raise FolderError("Select an accessible folder without symlinked parents.") from None
    except Exception:  # noqa: BLE001 - the SDK can raise provider-specific errors with secrets
        raise FolderError(_FAILED) from None


def _packaged_engine():
    workspace = Path(__file__).resolve().parents[1]
    if workspace.parts[-3:] != ("Contents", "Resources", "Workspace"):
        return None
    import local

    options = local.engine_options()
    return Path(options[1]) if options[0] == "--bin" else None


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--store", required=True, help="Existing local store directory")
    parser.add_argument("--private-root", action="append", default=[])
    parser.add_argument("--json", action="store_true", required=True)
    args = parser.parse_args(argv)

    def emit(**body):
        print(json.dumps(body, separators=(",", ":")), flush=True)

    stopped = False

    def cancel(*_):
        nonlocal stopped
        stopped = True

    signal.signal(signal.SIGTERM, cancel)
    signal.signal(signal.SIGINT, cancel)
    try:
        line = sys.stdin.buffer.readline(65537)
        if len(line) > 65536:
            raise FolderError(_INVALID)
        request = astra.decode(line)
        store = _absolute(args.store)
        with _dir(store):
            pass
        result = run(
            Repo(store),
            request,
            lambda p: emit(progress=p),
            private_roots=args.private_root,
            cancelled=lambda: stopped,
            native=_packaged_engine() if request.get("action") in ("import", "verify") else None,
        )
        emit(result=result)
        return 0
    except FolderError as exc:
        emit(error=str(exc))
    except (astra.Error, ValueError, OSError, RecursionError):
        emit(error=_FAILED)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
