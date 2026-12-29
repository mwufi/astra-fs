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
import stat
import sys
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
from reference.driftfs.store import Conflict, Missing
from scripts import astra


class FolderError(Exception):
    """Only fixed, credential-free messages from this module may be shown in the app."""


_CHANGED = "The source changed. Pause writers and scan the folder again."
_EXISTS = "Choose a new destination. Astra never overwrites an existing folder."
_LINK = "A link could escape this folder. Select a common parent or remove the external link."
_PRIVATE = "Keep the folder separate from Astra's store, cache and private settings."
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
        info.st_mode,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
    )


def _scan(local, path, report=None, *, reviewed=None, packer=None):
    """Use directory descriptors throughout. A second pass never uploads unreviewed bytes."""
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
    if reviewed is not None and signatures != reviewed[1]:
        raise FolderError(_CHANGED)
    if report:
        report.send(done=True)
    return rows, signatures


def _summary(path, rows):
    """Logical tree identity remains independent of timestamps and pack placement."""
    h = hashlib.sha256(encode(["astra-folder-v1", path]))
    totals = {"files": 0, "directories": 0, "links": 0, "bytes": 0}
    for rel in sorted(rows):
        row = rows[rel]
        kind = row["kind"]
        if kind == "file":
            totals["files"] += 1
            totals["bytes"] += row["size"]
            value = [row["mode"], row["size"], [c[:2] for c in row["chunks"]]]
        elif kind == "dir":
            totals["directories"] += 1
            value = row["mode"]
        else:
            totals["links"] += 1
            value = row["target"]
        h.update(encode([rel, kind, value]))
    return dict(path=path, manifest=h.hexdigest(), **totals)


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


def _run(repo, request, progress, private_roots, cancelled):
    action = request.get("action") if isinstance(request, dict) else None
    if action not in _FIELDS or set(request) != _FIELDS[action] | {"action", "path"}:
        raise FolderError(_INVALID)
    path = astra.relative(request["path"])
    if _fold(path.split("/")[0]) == astra.CLONE:
        raise FolderError("Choose a destination outside the reserved .astra.json path.")
    local = _absolute(request["destination" if action == "restore" else "source"])
    _separate(local, (getattr(repo.io.store, "root", None), repo.cache.root, *private_roots))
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
    else:
        reviewed = _scan(local, path, _Progress(progress, "scan"))
        if _summary(path, reviewed[0])["manifest"] != result["manifest"]:
            raise FolderError("The folder and the selected revision differ. Keep your local copy.")
        _pack_data(repo, rows, _Progress(progress, "verify"))
        _scan(local, path, reviewed=reviewed)
    return result


def run(repo, request, progress=None, *, private_roots=(), cancelled=None):
    """Perform a single operation. Local paths, provider errors and secrets stay private."""
    try:

        def report(event):
            _check_cancelled(cancelled)
            if progress:
                progress(event)

        _check_cancelled(cancelled)
        return _run(repo, request, report, private_roots, cancelled)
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
