"""Live path and inode view over an Astra branch or immutable revision."""

from __future__ import annotations

import base64
import errno
import hashlib
import itertools
import os
import sqlite3
import threading
import time
import unicodedata
import uuid
from collections import defaultdict
from contextlib import ExitStack
from dataclasses import dataclass, replace
from functools import wraps
from pathlib import PurePosixPath

import astra
from journal import MAX_RANGES, PAGE, Attempt, Edit, Journal, Pages

ROOT = 1
FINDER = {".DS_Store", ".Spotlight-V100", ".TemporaryItems", ".Trashes", ".fseventsd", "Icon\r"}
SIDECAR_BYTES = 32 << 20


def fail(code):
    raise OSError(code, os.strerror(code))


def name_key(name):
    return unicodedata.normalize("NFC", name)


def check_name(name):
    if not isinstance(name, str) or name in ("", ".", "..") or "/" in name or "\0" in name:
        fail(errno.EINVAL)
    if len(name.encode()) > 255:
        fail(errno.ENAMETOOLONG)


def local_name(path):
    return any(name in FINDER or name.startswith("._") for name in path.split("/"))


def validate_link(path, target, scope=None):
    # READLINK lets the kernel continue path resolution. Never return a host
    # path, or a target that climbs above its mounted root or write grant.
    if not isinstance(target, str) or not target or "\0" in target or target.startswith("/"):
        fail(errno.EINVAL)
    if len(target.encode()) > 4095:
        fail(errno.ENAMETOOLONG)
    if scope:
        if not path.startswith(scope + "/"):
            fail(errno.EACCES)
        path = path[len(scope) + 1:]
    depth = path.count("/")
    for part in target.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            if not depth:
                fail(errno.EACCES if scope else errno.EINVAL)
            depth -= 1
        else:
            # A named component might be a symlink. Never cancel it with '..'.
            depth = 0


def metadata_ops(path, old_mode, mode, mtime):
    ops = []
    if old_mode != mode:
        ops.append({"op": "chmod", "path": path, "mode": mode})
    if mtime is not None:
        ops.append({"op": "timestamp", "path": path, "mtime": mtime})
    return ops


def changed_part(offset, data, previous):
    """Trim unchanged page edges without another remote read or a byte-by-byte scan."""
    if previous is None or not data:
        return offset, data
    if data == previous:
        # A no-op write still needs a valid nonempty patch, including after an
        # app issues a page-aligned save of data it never changed.
        return offset, data[:1]
    first, end = 0, len(data)
    lo, hi = first, end
    while lo < hi:
        mid = (lo + hi) // 2
        if data[lo:mid + 1] == previous[lo:mid + 1]:
            lo = mid + 1
        else:
            hi = mid
    first = lo
    lo, hi = first + 1, end
    while lo < hi:
        mid = (lo + hi) // 2
        if data[mid:hi] == previous[mid:hi]:
            hi = mid
        else:
            lo = mid + 1
    return offset + first, data[first:lo]


def operation(method):
    @wraps(method)
    def invoke(self, *args, **kwargs):
        with self.lock:
            if self.closed:
                fail(errno.ESTALE)
            try:
                return method(self, *args, **kwargs)
            except astra.Conflict:
                self.changed.set()
                fail(errno.EAGAIN)
            except astra.Interrupted:
                fail(errno.ENETDOWN)
            except sqlite3.Error as error:
                # Python 3.10 only exposes SQLite's canonical error message.
                kind = getattr(error, "sqlite_errorname", None)
                if kind == "SQLITE_FULL" or (kind is None and error.args == ("database or disk is full",)):
                    fail(errno.ENOSPC)
                fail(errno.EIO)
            except (astra.Error, KeyError, ValueError, TypeError):
                fail(errno.EIO)
    return invoke


@dataclass
class Node:
    ino: int
    path: str
    kind: str
    mode: int
    mtime: int
    size: int
    edit: Edit | None = None


class _ReaderBusy(Exception):
    """Retry the pinned lookup after the current miss populates the cache."""


class FileSystem:
    """Single-writer journal with concurrent pinned reads and async publication."""

    def __init__(self, api, ref, folder, *, writable=True, delay=0.8):
        self.api = api
        self.remote = astra.Gateway.session(api.origin, api.token)
        # A filesystem call must not sit behind the CLI's multi-minute retry
        # budget. The sync worker owns reconnects and long-running uploads.
        self.api.read_attempts = 1
        self.api.operation_timeout = 10
        self.remote.read_timeout = 12
        self.remote.read_attempts = 1
        self.pinned = bool(astra.COMMIT.fullmatch(ref))
        self.ref = astra.commit(ref) if self.pinned else astra.branch(ref)
        access = api.json("access")
        self.writable = bool(writable and not self.pinned and access["branch"] in ("*", ref))
        self.scope = access["subtree"]
        self.limit = int(access["max_upload"])
        self.patch_max = min(4 << 20, int(access.get("patch_max", 0)))
        self.remote.track_parents = access.get("head_parents") is True
        self.patch_metadata = access.get("patch_metadata") is True
        self.upload_metadata = access.get("upload_metadata") is True
        self.lock = threading.RLock()
        self.sync_lock = threading.Lock()
        self._idle = threading.Condition(self.lock)
        self._reader = None
        self._fetching = False
        self._reads = 0
        self.closed = False
        self.changed = threading.Event()
        self.delay = delay
        self.pages = Pages(api, small_ranges=access.get("small_ranges") is True)
        self.upload_pages = Pages(self.remote, 8 << 20)
        self.writing = None
        self.conflicts = 0
        self.publications = 0
        self.last_change = {}
        self.ids = itertools.count(ROOT + 1)
        self.nodes = {}
        self.paths = {}
        self.children = {}
        self.system = {}
        self.pin = None
        self.entries = {}
        tree = self.api.tree(self.ref)
        self.journal = Journal(folder)
        try:
            # NFS holds belong to edits, never to a filename. Keep their
            # publication policy in the same transaction as the local name.
            self.retained = set()
            if self.journal.db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='nfs_retained'"
            ).fetchone():
                self.retained.update(row[0] for row in self.journal.db.execute(
                    "SELECT file FROM nfs_retained"
                ))
            self._restore(tree)
        except BaseException:
            self.journal.close()
            raise

    def _allowed(self, path):
        return self.writable and (not self.scope or path == self.scope or path.startswith(self.scope + "/"))

    def _check(self, path):
        if not self._allowed(path):
            fail(errno.EROFS if not self.writable else errno.EACCES)
        if len(path.encode()) > 4095:
            fail(errno.ENAMETOOLONG)

    def _node(self, ino):
        node = self.nodes.get(ino)
        if node is None:
            fail(errno.ESTALE)
        return node

    def _directory(self, ino):
        node = self._node(ino)
        if node.kind != "dir":
            fail(errno.ENOTDIR)
        return node

    def _child(self, parent, name, new=False):
        root = self._directory(parent)
        check_name(name)
        name = name_key(name)
        if new:
            # NFC can expand a valid input past the gateway's component limit.
            check_name(name)
        child = self.children[parent].get(name)
        if child is not None:
            return self._node(child).path
        if not new:
            fail(errno.ENOENT)
        return (root.path + "/" if root.path else "") + name

    def _conflict(self, edit, entries, used):
        directory, _, name = edit.path.rpartition("/")
        if directory and entries.get(directory, {}).get("kind") != "dir":
            directory = self.scope or ""
            if directory and entries.get(directory, {}).get("kind") != "dir":
                fail(errno.ESTALE)
        prefix = directory + "/" if directory else ""
        suffix = PurePosixPath(name).suffix
        stem = name[:-len(suffix)] if suffix else name
        if len(suffix.encode()) > 40:
            suffix = ""
        for attempt in range(64):
            extra = "" if not attempt else f"-{attempt}"
            tail = f" (conflict {edit.key[:8]}{extra}){suffix}"
            room = min(255, 4095 - len(prefix.encode())) - len(tail.encode())
            if room < 1:
                fail(errno.ENAMETOOLONG)
            path = prefix + stem.encode()[:room].decode("utf-8", "ignore") + tail
            if name_key(path) not in used:
                self._check(path)
                return replace(edit, path=path, expected=None)
        fail(errno.EEXIST)

    def _load(self, tree, moved=None, *, retired=(), receipts=(), rejected=()):
        """Overlay unacknowledged edits, never overwrite a newer remote file."""
        entries = {}
        now = time.time_ns()
        for item in tree["entries"]:
            path = item["path"]
            if local_name(path):
                continue
            if item["kind"] == "link":
                validate_link(path, item.get("target"))
            if item["kind"] == "file":
                astra.commit(item["content_id"])
            entries[path] = item
        # The Mac kernel can leave an AppleDouble file behind when a different
        # machine removes its parent. Never let it block subsequent refreshes.
        for path in list(self.system):
            parent, slash, name = path.rpartition("/")
            asset = parent + slash + name[2:] if name.startswith("._") else None
            orphan = not moved and asset in self.entries and asset not in entries
            if orphan or parent and entries.get(parent, {}).get("kind") != "dir":
                self.system.pop(path)
        pending = {}
        conflicts = 0
        accepted = set()
        with self.journal.db:
            # A failed refresh must leave both the old pin and its dirty
            # extents usable. Validate the new inode map before committing.
            for key in rejected:
                self.journal.clear_attempt(key)
            for current, edit, pin, row in receipts:
                active = entries.get(edit.path)
                if edit.path not in retired and active and active.get("content_id") == row["content_id"]:
                    accepted.add(edit.key)
                mode_pending = (edit.key in accepted and row["mode"] != edit.mode
                                and active["mode"] == row["mode"])
                time_pending = (edit.key in accepted and edit.mtime_version != 0 and row["mtime"] != edit.mtime
                                and active["mtime"] == row["mtime"])
                if edit.key in accepted and 0 < current.mtime_version <= edit.version and not time_pending:
                    # The old request was applied or superseded by a peer.
                    # A later chmod alone must not replay it over a newer time.
                    current = replace(current, mtime=active["mtime"], mtime_version=0)
                self._settle(current, edit, pin, row, mode_pending, time_pending)
            edits = self.journal.edits()
            used = {name_key(p) for p in entries} | {name_key(e.path) for e in edits}
            self.journal.clear_renames(tree["commit"])
            for edit in edits:
                if moved and edit.path == moved[0]:
                    edit = replace(edit, path=moved[1], expected_pin=tree["commit"])
                    self.journal.save(edit)
                self._check(edit.path)
                target = entries.get(edit.path)
                current = target.get("content_id") if target else None
                parent = edit.path.rpartition("/")[0]
                if (edit.path in retired or current != edit.expected or target and target["kind"] != "file"
                        or parent and entries.get(parent, {}).get("kind") != "dir"):
                    edit = self._conflict(edit, entries, used)
                    self.journal.save(edit)
                    used.add(name_key(edit.path))
                    conflicts += 1
                elif target and not edit.mode_changed and edit.mode != target["mode"]:
                    # Content edits must not undo a collaborator's chmod.
                    edit = replace(edit, mode=target["mode"])
                    self.journal.save(edit)
                pending[edit.path] = edit
            view = self._index(entries, pending, moved, accepted, retired, now)

        reclaim = not pending and (not self.nodes or any(n.edit for n in self.nodes.values()))
        self.nodes, self.paths, self.children = view
        if self.retained:
            self.retained.intersection_update(e.key for e in edits)
        self.pin, self.entries = tree["commit"], entries
        self.conflicts += conflicts
        self.publications += len(receipts)
        if receipts:
            dirty = {e.key for e in edits}
            for current, *_ in receipts:
                if current.key not in dirty:
                    self.last_change.pop(current.key, None)
        if reclaim:
            self.journal.reclaim()

    def _index(self, entries, pending, moved, accepted, retired, now):
        dirty = {e.key for e in pending.values()}
        prior = {n.path: n for n in self.nodes.values() if n.path not in retired}
        by_edit = {n.edit.key: n for n in self.nodes.values() if n.edit is not None}
        if moved:
            old, new = moved
            for path in list(prior):
                if path == old or path.startswith(old + "/"):
                    prior[new + path[len(old):]] = prior.pop(path)
        root_time = self.nodes[ROOT].mtime if ROOT in self.nodes else now
        nodes = {ROOT: Node(ROOT, "", "dir", 0o755, root_time, 4096)}
        paths = {"": ROOT}
        children = defaultdict(dict)
        changed_dirs = set()
        for path in sorted(entries.keys() | pending.keys() | self.system.keys()):
            edit = pending.get(path)
            if edit:
                kind, mode, mtime, size = "file", edit.mode, edit.mtime, edit.size
                old = by_edit.get(edit.key) or prior.get(path)
            elif path in self.system:
                blob = self.system[path]
                kind, mode, mtime, size = "file", 0o600, blob[0], len(blob[1])
                old = prior.get(path)
            else:
                obj = entries[path]
                kind, mode, mtime = obj["kind"], obj["mode"], obj["mtime"]
                size = len(obj["target"].encode()) if kind == "link" else obj.get("size", 4096)
                old = prior.get(path)
                if (old and old.kind == kind == "link"
                        and self.entries[old.path]["target"] != obj["target"]):
                    old = None
                # A recovered save may already have been replaced by a later
                # peer commit. Reuse the writer's inode only for its own bytes.
                if old and old.edit and (old.edit.key in dirty or old.edit.key not in accepted):
                    old = None
                # A clean file replaced by a peer gets a distinct handle.
                # A writer still holding the prior handle must reopen before
                # modifying a version it has never seen.
                if (old and not old.edit and old.kind == kind == "file"
                        and self.entries[old.path]["content_id"] != obj["content_id"]):
                    old = None
            parent, _, name = path.rpartition("/")
            if parent not in paths:
                raise astra.Error("Missing drive parent")
            if old and old.kind == kind and old.ino not in nodes:
                ino = old.ino
            else:
                ino = next(self.ids)
                changed_dirs.add(parent)
            siblings = children[paths[parent]]
            if name_key(name) in siblings:
                raise astra.Error("Ambiguous Unicode file names on the drive")
            paths[path] = ino
            nodes[ino] = Node(ino, path, kind, mode, mtime, size, edit)
            siblings[name_key(name)] = ino
        for ino, node in nodes.items():
            if node.kind == "dir":
                old = self.nodes.get(ino)
                # Accept the pinned time on open and on a remote change,
                # including backdating. Local child changes still need a
                # fresh directory cookie when the pinned time is unchanged.
                if node.path:
                    if not old or self.entries[old.path]["mtime"] != node.mtime:
                        continue
                    if children[ino].keys() == self.children.get(ino, {}).keys():
                        # A peer's data write replaces a child's handle without
                        # adding or removing a directory entry.
                        node.mtime = old.mtime
                        continue
                if node.path in changed_dirs or children[ino] != self.children.get(ino, {}):
                    node.mtime = now
                elif old:
                    node.mtime = max(old.mtime, node.mtime)
        return nodes, paths, children

    def _reload(self):
        self._load({"commit": self.pin, "entries": list(self.entries.values())})

    @operation
    def getattr(self, ino):
        node = self._node(ino)
        mode = node.mode & 0o777
        if not self._allowed(node.path):
            mode &= ~0o222
        attrs = {"kind": node.kind, "size": node.size, "mtime": node.mtime, "mode": mode}
        if node.edit and node.edit.key in self.retained:
            attrs["retained"] = True
        return attrs

    @operation
    def lookup(self, parent, name):
        directory = self._directory(parent)
        if name == ".":
            return parent
        if name == "..":
            return self.paths[directory.path.rpartition("/")[0]]
        return self.paths[self._child(parent, name)]

    @operation
    def readdir(self, ino):
        self._directory(ino)
        return [(self.nodes[child].path.rpartition("/")[2], child) for child in self.children[ino].values()]

    @operation
    def readlink(self, ino):
        node = self._node(ino)
        if node.kind != "link":
            fail(errno.EINVAL)
        return self.entries[node.path]["target"]

    @operation
    def symlink(self, parent, name, target):
        path = self._child(parent, name, new=True)
        self._check(path)
        if path in self.paths:
            fail(errno.EEXIST)
        if local_name(path):
            fail(errno.EACCES)
        validate_link(path, target, self.scope)
        self._load(self._apply([{"op": "symlink", "path": path, "target": target}]))
        return self.paths[path]

    @operation
    def read(self, ino, offset, count):
        return self._read(ino, offset, count, self.pages.part)

    @operation
    def read_with_attrs(self, ino, offset, count):
        """Capture bytes and post-READ attributes from one inode generation."""
        attrs = self.getattr(ino)
        # Preserve subclass overlays and adapters with their own page providers.
        if type(self).read is not FileSystem.read or type(self.pages) is not Pages:
            return self.read(ino, offset, count), attrs
        return self._read(ino, offset, count, self._pinned_part), attrs

    def _read(self, ino, offset, count, part):
        node = self._node(ino)
        if node.kind != "file":
            fail(errno.EISDIR if node.kind == "dir" else errno.EINVAL)
        if offset < 0 or not 0 <= count <= 1 << 20:
            fail(errno.EINVAL)
        if offset >= node.size or count == 0:
            return b""
        if node.path in self.system:
            return self.system[node.path][1][offset:offset + count]
        if node.edit:
            return self.journal.read(self.pages, node.edit, offset, count)
        return part(self.pin, node.path, node.size, offset, min(node.size, offset + count))

    def _pinned_part(self, pin, path, size, start, end):
        # Never revisit the live inode after releasing the lock. Refresh,
        # rename or a local edit may have changed its mapping in the meantime.
        self._reads += 1
        try:
            while True:
                # A miss waiting for the reader did not consume the promotion
                # hint. Restore it before letting the next caller use the cache.
                dense = self.pages._dense
                try:
                    return self.pages.part(pin, path, size, start, end, read=self._read_range)
                except _ReaderBusy:
                    self.pages._dense = dense
                    self._idle.wait()
                    if self.closed:
                        fail(errno.ESTALE)
        finally:
            self._reads -= 1
            if self.closed and not self._reads:
                self._idle.notify_all()

    def _read_range(self, *args):
        # Called under the inode lock only on a miss. Keep one dedicated
        # connection so ordinary reads and mutations retain exclusive use of api.
        if self.closed:
            fail(errno.ESTALE)
        if self._fetching:
            raise _ReaderBusy
        if self._reader is None:
            reader = astra.Gateway.session(self.api.origin, self.api.token)
            reader.read_attempts = self.api.read_attempts
            reader.operation_timeout = self.api.operation_timeout
            self._reader = reader
        self._fetching = True
        lock = self.lock
        lock.release()
        try:
            self._reader.read(*args)
        finally:
            lock.acquire()
            self._fetching = False
            self._idle.notify_all()

    def _edit(self, node):
        self._check(node.path)
        if node.kind != "file":
            fail(errno.EISDIR if node.kind == "dir" else errno.EINVAL)
        if node.edit:
            return node.edit
        content = self.entries[node.path]["content_id"]
        return Edit(uuid.uuid4().hex, node.path, node.size, node.mtime, node.mode,
                    content, self.pin, node.path, node.size, node.size, source_content=content, sparse=True)

    def _mark(self, node, edit):
        node.size, node.mtime, node.mode, node.edit = edit.size, edit.mtime, edit.mode, edit
        self.last_change[edit.key] = time.monotonic()
        self.changed.set()

    def _sidecar_limit(self, path, size):
        if size > 8 << 20:
            fail(errno.EFBIG)
        if size > len(self.system[path][1]) and size + sum(
            len(data) for p, (_, data) in self.system.items() if p != path
        ) > SIDECAR_BYTES:
            fail(errno.ENOSPC)

    @operation
    def write(self, ino, offset, data):
        node = self._node(ino)
        self._check(node.path)
        if node.kind != "file":
            fail(errno.EISDIR if node.kind == "dir" else errno.EINVAL)
        if offset < 0 or len(data) > 1 << 20:
            fail(errno.EINVAL)
        if not data:
            return 0
        end = offset + len(data)
        if end > self.limit:
            fail(errno.EFBIG)
        if node.path in self.system:
            self._sidecar_limit(node.path, end)
            blob = bytearray(self.system[node.path][1])
            if len(blob) < end:
                blob.extend(bytes(end - len(blob)))
            blob[offset:end] = data
            self.system[node.path] = (time.time_ns(), bytes(blob))
            node.mtime, node.size = self.system[node.path][0], len(blob)
        else:
            with self.journal.db:
                old = self._edit(node)
                edit = self.journal.write(replace(old, mtime=time.time_ns()), offset, data,
                                          uploading=self.writing == old.key)
            self._mark(node, edit)
        return len(data)

    @operation
    def fsync(self, ino):
        # The inode lock orders this barrier after every preceding FULL commit.
        # No checkpoint or remote acknowledgement is required for local fsync.
        self._node(ino)
        self.changed.set()

    def _apply(self, ops, message="Edit Astra files"):
        if not ops:
            return {"commit": self.pin, "entries": list(self.entries.values())}
        payload = {"branch": self.ref, "base": self.pin, "message": message, "ops": ops}
        reply = self.api.json("apply", payload, repeat=False)
        tree = self.api.tree(astra.commit(reply["commit"]))
        self.publications += 1
        return tree

    @operation
    def create(self, parent, name, mode, *, directory=False, exclusive=False):
        path = self._child(parent, name, new=True)
        self._check(path)
        if path in self.paths:
            if directory or exclusive:
                fail(errno.EEXIST)
            node = self._node(self.paths[path])
            if node.kind != "file":
                fail(errno.EISDIR if node.kind == "dir" else errno.EEXIST)
            return node.ino
        if local_name(path):
            # Finder sidecars live only in this mount and never enter history.
            if directory:
                fail(errno.EACCES)
            if len(self.system) >= 8192:
                fail(errno.ENOSPC)
            self.system[path] = (time.time_ns(), b"")
            self._reload()
        elif directory:
            self._load(self._apply([{"op": "mkdir", "path": path, "mode": mode & 0o777}]))
        else:
            edit = Edit(uuid.uuid4().hex, path, 0, time.time_ns(), mode & 0o777,
                        None, None, None, 0, 0, sparse=True)
            with self.journal.db:
                self.journal.save(edit)
            self._reload()
            self._mark(self._node(self.paths[path]), edit)
        return self.paths[path]

    @operation
    def setattr(self, ino, *, size=None, mode=None, mtime=None):
        node = self._node(ino)
        self._check(node.path)
        if not node.path:
            fail(errno.EPERM)
        if node.kind == "link":
            fail(errno.ENOTSUP)
        if mtime is not None:
            if type(mtime) is not int:
                fail(errno.EINVAL)
            if not -(1 << 63) <= mtime < 1 << 63:
                fail(errno.EOVERFLOW)
        if size is not None:
            if node.kind == "dir":
                fail(errno.EISDIR)
            if size < 0:
                fail(errno.EINVAL)
            if size > self.limit:
                fail(errno.EFBIG)
        mode = node.mode if mode is None else mode & 0o777
        stamp = mtime
        if stamp is None:
            # Changing permissions alone leaves the data modification time intact.
            stamp = node.mtime if size is None else time.time_ns()
        if node.path in self.system:
            if size is not None:
                self._sidecar_limit(node.path, size)
            data = self.system[node.path][1]
            if size is not None:
                data = data[:size].ljust(size, b"\0")
            self.system[node.path] = stamp, data
            node.mode, node.size, node.mtime = mode, len(data), stamp
        elif node.edit or size is not None and size != node.size:
            edit = self._edit(node)
            with self.journal.db:
                requested = edit.version + 1 if mtime is not None else 0
                if mtime is None and edit.mtime_version and (size is None or size == edit.size):
                    stamp, requested = edit.mtime, edit.mtime_version
                if size is not None:
                    edit = self.journal.resize(edit, size)
                edit = replace(edit, mode=mode, mtime=stamp, mtime_version=requested,
                               version=edit.version + 1, mode_changed=edit.mode_changed or mode != edit.mode)
                self.journal.save(edit)
            self._mark(node, edit)
        elif mode != node.mode or mtime is not None:
            self._load(self._apply(metadata_ops(node.path, node.mode, mode, mtime)))
            if mtime is not None and node.kind == "dir":
                # A request may restore the same stored time over a local cookie.
                self._node(ino).mtime = self.entries[node.path]["mtime"]

    def _check_move_or_remove(self, path):
        pending = {n.edit.key for n in self.nodes.values()
                   if n.edit and (n.path == path or n.path.startswith(path + "/"))}
        if self.writing in pending:
            fail(errno.EBUSY)
        # A lost reply can leave a newly created remote file absent from
        # self.entries. A local-only move or delete would abandon its receipt
        # and report success while the server still has the original name.
        if pending and any(a.edit.key in pending for a in self.journal.attempts()):
            self.changed.set()
            fail(errno.EAGAIN)

    @operation
    def remove(self, parent, name, *, directory=False, retained_ino=None):
        path = self._child(parent, name)
        self._check(path)
        node = self._node(self.paths[path])
        if retained_ino is not None and node.ino != retained_ino:
            # A late kernel REMOVE must never unlink a peer's replacement.
            fail(errno.ESTALE)
        if directory != (node.kind == "dir"):
            fail(errno.ENOTDIR if directory else errno.EISDIR)
        self._check_move_or_remove(path)
        if directory and any(not local_name(self.nodes[n].path) for n in self.children[node.ino].values()):
            fail(errno.ENOTEMPTY)
        tree = self._apply([{"op": "delete", "path": path}] if path in self.entries else [])
        if node.edit:
            with self.journal.db:
                self.journal.forget(node.edit)
            self.last_change.pop(node.edit.key, None)
        for key in list(self.system):
            if key == path or key.startswith(path + "/"):
                self.system.pop(key)
        self._load(tree)

    @operation
    def rename(self, parent, name, to_parent, to_name, *, nfs_hold=False):
        source = self._child(parent, name)
        dest = self._child(to_parent, to_name, new=True)
        self._check(source)
        self._check(dest)
        if source == dest:
            return
        if dest.startswith(source + "/"):
            fail(errno.EINVAL)
        self._check_move_or_remove(source)
        self._check_move_or_remove(dest)
        node = self._node(self.paths[source])
        target = self.nodes.get(self.paths.get(dest))
        if nfs_hold and target:
            fail(errno.EEXIST)
        if node.kind == "link":
            validate_link(dest, self.entries[source]["target"], self.scope)
        if node.kind == "dir":
            for path, entry in self.entries.items():
                if entry["kind"] == "link" and path.startswith(source + "/"):
                    validate_link(dest + path[len(source):], entry["target"], self.scope)
        if target:
            if (node.kind == "dir") != (target.kind == "dir"):
                fail(errno.ENOTDIR if node.kind == "dir" else errno.EISDIR)
            if target.kind == "link" and source not in self.entries:
                # A new file's deferred upload must never follow a link or
                # remove it before the replacement has been published.
                fail(errno.ENOTSUP)
            if target.kind == "dir" and self.children[target.ino]:
                fail(errno.ENOTEMPTY)
        if local_name(source) or local_name(dest):
            if source not in self.system or not local_name(dest):
                fail(errno.EACCES)
            self.system[dest] = self.system.pop(source)
            self._reload()
            return
        if nfs_hold and parent == to_parent and target is None and node.kind == "file":
            return self._retain_nfs(node, dest)
        if node.kind == "dir" and len(dest.encode()) > len(source.encode()):
            # Check clean descendants and local sidecars as well as queued edits
            # before asking the gateway to move any part of the tree.
            for path in self.paths:
                if path.startswith(source + "/"):
                    self._check(dest + path[len(source):])
        ops = []
        if source in self.entries:
            if dest in self.entries:
                ops.append({"op": "delete", "path": dest})
            ops.append({"op": "rename", "path": source, "to": dest})
        # An uncommitted editor temporary can replace a regular file in a
        # single subsequent conditional upload. No missing-file window.
        edits = []
        for item in self.journal.edits():
            if item.path != source and not item.path.startswith(source + "/"):
                continue
            path = dest + item.path[len(source):]
            self._check(path)
            expected = item.expected if ops else self.entries.get(path, {}).get("content_id")
            edits.append(replace(item, path=path, expected=expected,
                                 mode_changed=item.mode_changed or not ops))
        if ops and node.kind == "file":
            with self.journal.db:
                message = self.journal.record_rename(
                    self.pin, source, dest, node.edit.key if node.edit else None
                )
            self.changed.set()
            tree = self._apply(ops, message)
        else:
            tree = self._apply(ops)
        with self.journal.db:
            self.journal.clear_renames(tree["commit"])
            if target and target.edit:
                self.journal.forget(target.edit)
                self.last_change.pop(target.edit.key, None)
            for item in edits:
                self.journal.save(replace(item, expected_pin=tree["commit"]))
                if item.key in self.retained and item.path == dest:
                    # Only a deliberate rename of this file releases a hold.
                    # Moving an ancestor or resolving a conflict must not.
                    self.journal.db.execute("DELETE FROM nfs_retained WHERE file=?", (item.key,))
        if node.edit:
            self.retained.discard(node.edit.key)
        for path in list(self.system):
            if path.startswith(source + "/"):
                self.system[dest + path[len(source):]] = self.system.pop(path)
        self._load(tree, moved=(source, dest))
        self.changed.set()

    def _retain_nfs(self, node, dest):
        """Retain the open inode locally while deleting only its original remote name."""
        if len(self.retained) >= 8192:
            fail(errno.ENOSPC)
        source = node.path
        edit = replace(self._edit(node), path=dest, expected=None, mode_changed=True)
        # Reuse the immutable source and dirty extents. No reads or extra
        # copies, even when the original file is much larger than local disk.
        with self.journal.db as db:
            self.journal.save(edit)
            db.execute("CREATE TABLE IF NOT EXISTS nfs_retained ("
                       "file TEXT PRIMARY KEY REFERENCES edits(file) ON DELETE CASCADE)")
            db.execute("INSERT OR IGNORE INTO nfs_retained VALUES (?)", (edit.key,))
            tree = self._apply([{"op": "delete", "path": source}] if source in self.entries else [])
        self.retained.add(edit.key)
        self._load(tree, moved=(source, dest))
        return node.ino

    def _record(self, attempt, *, verified_patch=False):
        with self.lock, self.journal.db:
            edit = attempt.edit
            if (verified_patch and attempt.commit is not None and attempt.commit != attempt.base
                    and attempt.sha256 is None and attempt.checks
                    and self.writing == edit.key and self.pin == attempt.base == edit.pin
                    and edit.source == edit.path and edit.size == edit.keep == edit.original
                    and not edit.mode_changed and not edit.mtime_version
                    and self.journal.recorded(replace(attempt, commit=None))):
                # A checked patch on this pin has exactly one possible CAS
                # winner. The FULL intent already binds its direct parent,
                # private marker, size and hashes of all changed ranges.
                # Until settlement, recover it exactly like a lost patch reply.
                # Commit-only replies still need their pin before fetching the tree.
                return
            self.journal.record(attempt)

    def _same_source(self, edit):
        """Only patch a destination identical to the original unmodified bytes."""
        if not edit.pin or not edit.source or not edit.expected:
            return False
        if edit.source_content is not None:
            return edit.source_content == edit.expected
        # Pre-upgrade pending edits lack source_content. Resolve just metadata,
        # including when a conflict copy was moved back to its original name.
        original = self.remote.tree(edit.pin)
        return any(r["path"] == edit.source and r.get("content_id") == edit.expected
                   for r in original["entries"])

    @dataclass(frozen=True)
    class _PatchReceipt:
        attempt: Attempt
        row: dict

    def _patch(self, frozen, base, message):
        edit = frozen.edit
        if (not self.patch_max or edit.expected is None or edit.pin is None
                or edit.size - edit.keep > self.patch_max):
            return None
        parts, checks, count = [], [], 0
        for offset, data in frozen.patch_parts():
            within = offset % PAGE
            with self.lock:
                prior = self.pages.cached(edit.pin, edit.source, offset - within)
            keep = max(0, edit.keep - offset)
            if keep == 0 or prior is not None:
                prior = (prior or b"")[within:within + min(keep, len(data))].ljust(len(data), b"\0")
            offset, data = changed_part(offset, data, prior)
            count += len(data)
            if count > self.patch_max or len(parts) >= MAX_RANGES:
                return None
            parts.append({"offset": offset, "data": base64.b64encode(data).decode("ascii")})
            checks.append((offset, len(data), hashlib.sha256(data).hexdigest()))
        if not parts and edit.keep == edit.size == edit.original:
            return None
        if edit.size > edit.keep:
            # Include zero-filled gaps, even where there are no journal pages.
            frozen.seek(edit.keep)
            suffix = frozen.read(edit.size - edit.keep)
            checks.append((edit.keep, len(suffix), hashlib.sha256(suffix).hexdigest()))
        payload = {"branch": self.ref, "base": base, "message": message, "path": edit.path,
                   "keep": edit.keep, "size": edit.size, "parts": parts}
        with self.lock:
            metadata = bool(edit.mtime_version or edit.mode != self.entries[edit.path]["mode"])
        if metadata:
            # A legacy patch and a later chmod expose the intermediate file.
            # Keep this edit queued instead of expanding it into a full upload.
            astra.require(self.patch_metadata, "update the gateway to publish sparse edits with metadata")
            payload["mode"] = edit.mode
            if edit.mtime_version:
                payload["mtime"] = edit.mtime
        attempt = Attempt(edit, base, message, checks=tuple(checks), atomic_metadata=metadata)
        self._record(attempt)
        # An old gateway ignores the header and answers with just the commit.
        overwrite = edit.original == edit.keep == edit.size
        headers = {"X-Astra-Patch-Receipt": "1"} if overwrite else None
        try:
            reply = self.remote.json("patch", payload, repeat=False, timeout=300, headers=headers)
        except astra.Error as error:
            if not str(error).startswith("gateway returned HTTP 413"):
                raise
            if metadata and edit.size > self.patch_max:
                # A rejected small metadata-bearing save on a large file
                # must not silently trigger a multi-gigabyte full upload.
                raise
            return None
        commit = astra.commit(reply.get("commit"))
        astra.require(commit != base, "Patch returned the unchanged base")
        attempt = replace(attempt, commit=commit)
        if not overwrite or "receipt" not in reply:
            return attempt
        # A malformed ACK is uncertain. Keep the pre-CAS evidence for _recover.
        receipt = reply["receipt"]
        astra.require(
            isinstance(receipt, dict) and type(receipt.get("v")) is int and receipt["v"] == 1
            and type(receipt.get("mtime")) is int
            and -(1 << 63) <= receipt["mtime"] < 1 << 63, "Invalid patch receipt",
        )
        content = astra.commit(receipt.get("content_id"))
        binding = [1, self.ref, base, attempt.commit, message, edit.path, edit.keep,
                   edit.size, edit.mode, receipt["mtime"], content, checks]
        astra.require(receipt.get("binding") == hashlib.sha256(astra.encode(binding)).hexdigest(),
                      "Inconsistent patch receipt")
        row = {"path": edit.path, "kind": "file", "mode": edit.mode, "size": edit.size,
               "mtime": receipt["mtime"], "content_id": content}
        self._check_metadata(attempt, row)
        return self._PatchReceipt(attempt, row)

    def _patch_settle(self, receipt, edit):
        """Under the inode lock, advance only the file changed by this direct child."""
        attempt, row = receipt.attempt, receipt.row
        old = self.entries.get(edit.path, {})
        if (self.pin != attempt.base or self.writing != edit.key or attempt.edit != edit
                or old.get("content_id") != edit.expected
                or old.get("size") != edit.size
                or (old.get("mode") != edit.mode and not attempt.atomic_metadata)):
            raise astra.Conflict("Patch base changed")
        node = self._node(self.paths[edit.path])
        if node.edit != edit:
            return False
        with self.journal.db:
            self._settle(edit, edit, attempt.commit, row, False, False)
            self.journal.clear_renames(attempt.commit)
        # Neither patch writer changes directory timestamps or child names.
        self.entries[edit.path] = row
        node.mtime, node.edit = row["mtime"], None
        self.pin = attempt.commit
        self.publications += 1
        self.last_change.pop(edit.key, None)
        self.journal.reclaim()
        return True

    def _publish(self, frozen, base):
        edit = frozen.edit
        # Stable across retries of this exact generation. A competing writer
        # cannot predict the marker from earlier public commit messages.
        identity = astra.encode([edit.key, edit.version, edit.path, base])
        message = f"Save from Astra Drive ({hashlib.sha256(identity).hexdigest()[:32]})"
        same_source = self._same_source(edit)
        attempt = None
        if (same_source and edit.original == edit.keep == edit.size
                and not frozen.has_data()):
            # Recovery may leave just the requested metadata pending.
            result = base
        else:
            patch = self._patch(frozen, base, message) if same_source else None
            if isinstance(patch, self._PatchReceipt):
                self._record(patch.attempt, verified_patch=True)
                return patch
            attempt = patch
            if attempt is None:
                if not self.upload_metadata:
                    # A legacy put inherits the destination mode, or creates
                    # a 0644 file. Never publish weaker permissions and depend
                    # on winning a later chmod against a moving branch.
                    with self.lock:
                        implicit = self.entries.get(edit.path, {}).get("mode", 0o644)
                    astra.require(edit.mode == implicit and not edit.mtime_version,
                                  "update the gateway to publish the requested file metadata")
                attempt = Attempt(edit, base, message, sha256=frozen.digest(),
                                  atomic_metadata=self.upload_metadata)
                self._record(attempt)
                payload = self._upload_payload(attempt)
                result = astra.transfer(self.remote, frozen, payload, lambda: None)
                attempt = replace(attempt, commit=astra.commit(result))
            self._record(attempt)
            result = attempt.commit
        tree = self.remote.tree(result)
        current = next(row for row in tree["entries"] if row["path"] == edit.path)
        if attempt is not None:
            astra.require(result != base, "content publication returned the unchanged base")
            self._check_metadata(attempt, current)
            return tree
        if result == base and current.get("content_id") != edit.expected:
            raise astra.Conflict("Metadata target changed")
        stamp = edit.mtime if edit.mtime_version and current["mtime"] != edit.mtime else None
        ops = metadata_ops(edit.path, current["mode"], edit.mode, stamp)
        if ops:
            message = "Save file permissions" if stamp is None else "Save file metadata"
            change = {"branch": self.ref, "base": result, "message": message, "ops": ops}
            # Only a metadata-only save or a pre-upgrade retry reaches here.
            ack = self.remote.json("apply", change, repeat=False)
            tree = self.remote.tree(astra.commit(ack["commit"]))
            saved = next(row for row in tree["entries"] if row["path"] == edit.path)
            astra.require(saved.get("content_id") == current["content_id"] and saved["mode"] == edit.mode
                          and (not edit.mtime_version or saved["mtime"] == edit.mtime),
                          "Inconsistent metadata acknowledgement")
        return tree

    def _upload_payload(self, attempt):
        fields = {"branch": self.ref, "base": attempt.base, "message": attempt.message,
                  "path": attempt.edit.path, "size": attempt.edit.size, "sha256": attempt.sha256}
        if attempt.atomic_metadata:
            fields["mode"] = attempt.edit.mode
            if attempt.edit.mtime_version:
                fields["mtime"] = attempt.edit.mtime
        return fields

    @staticmethod
    def _check_metadata(attempt, row):
        edit = attempt.edit
        astra.require(row.get("kind") == "file"
                      and type(row.get("size")) is int and row["size"] == edit.size
                      and type(row.get("mode")) is int and row["mode"] == edit.mode
                      and (not edit.mtime_version or type(row.get("mtime")) is int and row["mtime"] == edit.mtime),
                      "published file does not match the requested metadata")

    def _receipt(self, attempt, child):
        """Recover a full upload by its owner-bound request and original SHA-256."""
        size = attempt.edit.size
        try:
            payload = self._upload_payload(attempt)
            state = astra.position(self.remote.json("uploads", payload), size, metadata=payload)
            if child["message"] != attempt.message + "\n\nAstra-Upload: " + state["id"]:
                return False
            if state["commit"] is None and state["offset"] == size:
                # The branch has advanced. A lost CAS acknowledgment can only
                # be recovered by the gateway after checking the staged bytes.
                reply = self.remote.json("uploads/" + state["id"] + "/commit", {}, repeat=False)
                state = astra.position(reply, size, state["id"], metadata=payload)
            return state["commit"] == child["id"]
        except astra.Conflict:
            return False

    def _verified_patch(self, attempt, pin):
        edit = attempt.edit
        for start, length, expected in attempt.checks:
            data = self.upload_pages.part(pin, edit.path, edit.size, start, start + length)
            if hashlib.sha256(data).hexdigest() != expected:
                return False
        if not attempt.checks and edit.size:
            # A pure truncate has no dirty pages. Compare its surviving edge.
            first = max(0, edit.size - PAGE)
            old = self.upload_pages.part(edit.pin, edit.source, edit.original, first, edit.size)
            return old == self.upload_pages.part(pin, edit.path, edit.size, first, edit.size)
        return True

    def _save_child(self, tip, base):
        """Follow the pinned first-parent history until the attempted CAS."""
        # Missing a successful save and then seeing the original bytes again
        # could replay that save over a peer's revert. Never infer rejection
        # from the end of a page or an incomplete history.
        seen = set()
        while True:
            astra.require(tip not in seen, "Cyclic drive history")
            seen.add(tip)
            history = self.remote.json(f"log?ref={tip}&limit=64")["commits"]
            astra.require(isinstance(history, list) and 0 < len(history) <= 64, "Incomplete drive history")
            for child in history:
                parents = child["parents"]
                astra.require(child["id"] == tip and isinstance(parents, list) and parents,
                              "Inconsistent drive history")
                tip = astra.commit(parents[0])
                if tip == base:
                    return child

    def _accepted(self, attempt, tree):
        """Only the direct child of the attempted base can have won its CAS."""
        child = self._save_child(tree["commit"], attempt.base)
        if child["parents"] != [attempt.base]:
            return None
        tip = child["id"]
        if attempt.commit is not None and tip != attempt.commit:
            return None
        if attempt.sha256:
            if not child["message"].startswith(attempt.message + "\n\nAstra-Upload: "):
                return None
            if not attempt.commit and not self._receipt(attempt, child):
                return None
        elif child["message"] != attempt.message:
            return None
        saved = tree if tip == tree["commit"] else self.remote.tree(tip)
        row = next((r for r in saved["entries"] if r["path"] == attempt.edit.path), None)
        if not row or row["kind"] != "file" or row["size"] != attempt.edit.size:
            return None
        if attempt.atomic_metadata:
            self._check_metadata(attempt, row)
        if not attempt.sha256 and not self._verified_patch(attempt, tip):
            return None
        return tip, row

    def _recover(self, tree):
        """Resolve uncertain saves before the normal conflict-copy decision."""
        receipts, rejected = [], []
        for attempt in self.journal.attempts():
            edit = attempt.edit
            if tree["commit"] == attempt.base or not self._allowed(edit.path):
                continue
            current = next(e for e in self.journal.edits() if e.key == edit.key)
            result = self._accepted(attempt, tree) if current.path == edit.path else None
            if result is None:
                rejected.append(edit.key)
                continue
            pin, row = result
            receipts.append((current, edit, pin, row))
        return receipts, rejected

    @staticmethod
    def _identity(row):
        # chmod and utime on the same object can coexist with content edits.
        return row["kind"], row.get("content_id"), row.get("target")

    def _interrupted_names(self, tree, base=None, *, anchors=None):
        """Check intermediate pins once, including on multi-draft recovery.

        V1 has content identities but no durable inode numbers. Equal endpoints
        do not prove that an open handle survived a remove and recreate. Stop
        checking a path at its own observation, since _load already compares
        the endpoints. A missing or distant base means continuity is unknown.
        """
        tip = tree["commit"]
        if base == tip:
            return set()
        if base is not None:
            astra.commit(base)
        pending = {r["path"]: self._identity(r) for r in tree["entries"]
                   if anchors is None or (r["path"] in anchors and anchors[r["path"]] != tip)}
        retired = set()
        seen = set()
        # No file contents, at most 32 parent steps regardless of draft count.
        for _ in range(32):
            if not pending:
                return retired
            astra.require(tip not in seen, "Cyclic drive history")
            seen.add(tip)
            history = self.remote.json(f"log?ref={tip}&limit=1")["commits"]
            astra.require(isinstance(history, list) and len(history) == 1, "Incomplete drive history")
            child = history[0]
            parents = child["parents"]
            astra.require(child["id"] == tip and isinstance(parents, list), "Inconsistent drive history")
            if not parents:
                break
            tip = astra.commit(parents[0])
            if tip == base:
                return retired
            if anchors is not None:
                pending = {p: key for p, key in pending.items() if anchors[p] != tip}
                if not pending:
                    return retired
            intermediate = self.remote.tree(tip)
            rows = {r["path"]: self._identity(r) for r in intermediate["entries"]}
            changed = [p for p, key in pending.items() if rows.get(p) != key]
            for path in changed:
                del pending[path]
                retired.add(path)
        return retired.union(pending)

    def _restore(self, tree, interrupted=()):
        receipts, rejected = self._recover(tree)
        attempts = self.journal.renames(tree["commit"])
        moved, retired = self._confirmed_rename(tree, attempts) if attempts else (None, ())
        retired = set(retired)
        # The original source of an acknowledged draft can precede our own
        # write. Check its binding only from that receipt onwards. A proven
        # local move has already checked both endpoints through to the tip.
        anchors = {edit.path: pin for _, edit, pin, _ in receipts}
        if self.pin is None:
            for edit in self.journal.edits():
                if edit.expected and edit.path not in anchors:
                    anchors[edit.path] = edit.expected_pin or edit.pin
        retired.update(p for p in interrupted if p in self.entries and p not in anchors)
        if moved:
            for path in moved:
                retired.discard(path)
                anchors.pop(path, None)
        if anchors:
            retired.update(self._interrupted_names(tree, anchors=anchors))
        self._load(tree, moved, retired=retired, receipts=receipts, rejected=rejected)
        if moved:
            self.publications += 1

    def _confirmed_rename(self, tree, attempts):
        """Only follow a proven rename while its endpoint stayed intact. Never replay it."""
        def index(pin):
            snapshot = tree if pin == tree["commit"] else self.remote.tree(pin)
            return {r["path"]: r for r in snapshot["entries"]}

        pin = tree["commit"]
        later = []
        history = self.remote.json(f"log?ref={pin}&limit=8")["commits"]
        astra.require(isinstance(history, list) and 0 < len(history) <= 8, "Invalid drive history")
        for child in history:
            astra.require(child["id"] == pin, "Inconsistent drive history")
            if len(child["parents"]) != 1:
                break
            parent = astra.commit(child["parents"][0])
            attempt = attempts.get(child["message"])
            if attempt and parent == attempt[0]:
                _, source, dest, key = attempt
                unsafe = None, (source, dest)
                if not self._allowed(source) or not self._allowed(dest):
                    return unsafe
                # Match the complete namespace transition, allowing only the
                # parent directory timestamps assigned by the storage engine.
                expected = index(parent)
                original = expected.pop(source, None)
                if not original or original["kind"] != "file" or (
                    dest in expected and expected[dest]["kind"] != "file"
                ):
                    return unsafe
                expected[dest] = row = dict(original, path=dest)
                actual = index(pin)
                for folder in {p.rpartition("/")[0] for p in (source, dest)} - {""}:
                    if folder not in actual or folder not in expected:
                        return unsafe
                    expected[folder] = dict(expected[folder], mtime=actual[folder]["mtime"])
                if actual != expected:
                    return unsafe
                del actual, expected
                # The same bytes can disappear and return through another
                # writer. Inspect every intervening pin before moving edits.
                for revision in later:
                    active = index(revision)
                    if source in active or active.get(dest) != row:
                        return unsafe
                edits = {e.path: e for e in self.journal.edits()}
                edit = edits.get(source)
                if dest in edits or (key and (not edit or edit.key != key)):
                    return unsafe
                if edit and (edit.expected != row["content_id"] or
                             not key and (edit.pin != parent or edit.source != source)):
                    return unsafe
                return (source, dest), ()
            if not later and any(base == parent for base, *_ in attempts.values()):
                # A peer can move identical bytes over an edited destination.
                # Keep handles only when *both* endpoints remained unchanged.
                before, after = index(parent), index(pin)
                retired = set()
                for _, source, dest, _ in attempts.values():
                    if before.get(source) != after.get(source) or before.get(dest) != after.get(dest):
                        retired.update((source, dest))
                return None, retired
            later.append(pin)
            pin = parent
        # A merge or history gap can conceal a deletion followed by a peer
        # restoring the same name and bytes. Never write through that handle.
        return None, {p for _, source, dest, _ in attempts.values() for p in (source, dest)}

    def _settle(self, current, edit, pin, row, mode_pending, time_pending):
        content = astra.commit(row["content_id"])
        self.journal.clear_attempt(edit.key)
        if current.version == edit.version and not (mode_pending or time_pending):
            self.journal.forget(edit)
        else:
            # A later byte write inherits the old dirty chmod flag. Once
            # that mode is acknowledged, keep only a distinct pending mode
            # so a peer's subsequent chmod can take effect on refresh.
            newer_mode = (current.version != edit.version and current.mode_changed
                          and current.mode != edit.mode)
            updated = replace(current, expected=content, original=edit.size,
                              mode_changed=mode_pending or newer_mode,
                              keep=min(current.keep, edit.size),
                              pin=pin, source=edit.path, source_content=content, expected_pin=pin)
            self.journal.rebase(current, edit, updated)

    def _acknowledge(self, tree, edit):
        if isinstance(tree, self._PatchReceipt):
            if self._patch_settle(tree, edit):
                return
            # A later local generation needs normal overlay and rebase handling.
            tree = {"commit": tree.attempt.commit,
                    "entries": (self.entries | {edit.path: tree.row}).values()}
        row = next(row for row in tree["entries"] if row["path"] == edit.path)
        current = self._node(self.paths[edit.path]).edit
        if current is None or current.key != edit.key:
            fail(errno.ESTALE)
        receipt = (current, edit, tree["commit"], row)
        self._load(tree, receipts=(receipt,))

    def refresh(self):
        if self.pinned:
            return
        with self.lock:
            # Only the publisher may settle its live snapshot. A concurrent
            # refresh could otherwise consume the same receipt twice.
            if self.writing is not None:
                return
            before = self.pin
        pin = self.remote.head(self.ref)
        if pin != before:
            # A capable gateway already opens the commit to resolve the
            # head. An adjacent update costs no extra request or tree.
            adjacent = getattr(self.remote, "last_transition", None) == (before, pin)
            tree = self.remote.tree(pin)
            interrupted = () if adjacent else self._interrupted_names(tree, before)
            with self.lock:
                if self.pin == before and self.writing is None:
                    self._restore(tree, interrupted)

    def synchronize(self, *, force=False):
        """Refresh the branch and publish one stable local generation, if any."""
        with self.sync_lock:
            if self.closed:
                fail(errno.ESTALE)
            self.refresh()
            if not self.writable:
                return False
            try:
                with ExitStack() as snapshot:
                    with self.lock:
                        now = time.monotonic()
                        edit = next((e for e in self.journal.edits() if e.key not in self.retained
                                     and (force or now - self.last_change.get(e.key, 0) >= self.delay)), None)
                        if not edit:
                            return False
                        # Pin this generation before admitting another writer.
                        frozen = snapshot.enter_context(self.journal.freeze(self.upload_pages, edit))
                        self.writing = edit.key
                        base = self.pin
                    tree = self._publish(frozen, base)
                with self.lock:
                    self._acknowledge(tree, edit)
                return True
            finally:
                with self.lock:
                    self.writing = None

    def status(self):
        with self.lock:
            return {"commit": self.pin, "pending": len(self.journal.edits()), "conflicts": self.conflicts,
                        "retained": len(self.retained),
                        "writable": self.writable, "publications": self.publications,
                        "received": self.pages.received + self.upload_pages.received}

    def close(self):
        with self.sync_lock, self.lock:
            if not self.closed:
                self.closed = True
                self._idle.notify_all()
                self._idle.wait_for(lambda: not self._reads)
                with ExitStack() as cleanup:
                    if self._reader is not None:
                        cleanup.callback(self._reader.close)
                    cleanup.callback(self.remote.close)
                    cleanup.callback(self.api.close)
                    self.journal.close()
