"""Branch protocol and copy-on-write publication."""

from __future__ import annotations

import json
import re
import time
import uuid
from bisect import bisect_right
from collections import deque
from pathlib import Path

from .cache import Cache, Corrupt, Meter, check_id, digest
from .layout import Packer, check_path, check_tree, encode, key, pages, scan, uploads
from .snapshot import Snapshot
from .store import Conflict, LocalStore, Missing, S3Store, open_store


def _ref(name):
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", name) or re.fullmatch(
        "[0-9a-f]{64}", name
    ):
        raise ValueError("expected a branch name, e.g. main or agent-1")
    return "refs/" + name


def identity(e):
    """Compare logical content, not pack locations or incidental timestamp changes."""
    if e is not None:
        return (e["kind"], e["mode"], e.get("target"), tuple(c[0] for c in e.get("chunks", ())))


def differences(a, b):
    for name in sorted(a.keys() | b.keys()):
        if identity(a.get(name)) != identity(b.get(name)):
            yield ("A" if name not in a else "D" if name not in b else "M"), name


class Repo:
    def __init__(self, store, cache_dir=None, workers=8, *, disk_bytes=1024 << 20):
        if not 1 <= workers <= 64:
            raise ValueError("workers must be between 1 and 64")
        self.workers = workers
        self.io = Meter(open_store(str(store)) if isinstance(store, (str, Path)) else store)
        backend = self.io.store
        if cache_dir and disk_bytes:
            # The same digest in a different bucket cannot prove a commit exists here.
            if isinstance(backend, LocalStore):
                namespace = ["local", str(backend.root)]
            elif isinstance(backend, S3Store):
                endpoint = getattr(getattr(backend.client, "meta", None), "endpoint_url", None)
                namespace = ["s3", endpoint, backend.bucket, backend.prefix]
            else:
                namespace = ["other", str(backend)]
            cache_dir = Path(cache_dir).expanduser() / digest(encode(namespace))
        self.cache = Cache(cache_dir, disk=disk_bytes)

    def blob(self, kind, h):
        return self.cache.get(h, lambda: self.io.get(key(kind, h)))

    def origin(self, kind, h):
        data = self.io.get(key(kind, h))
        if digest(data) != h:
            raise Corrupt(f"origin verification failed: {kind}/{h}")
        return data

    def head(self, branch):
        raw, tag = self.io.read_ref(_ref(branch))
        return check_id(raw.decode("ascii")), tag

    def snapshot(self, revision="main"):
        h = revision if re.fullmatch("[a-f0-9]{64}", revision) else self.head(revision)[0]
        return Snapshot(self, h, json.loads(self.blob("commits", h)))

    def _source(self, revision):
        if re.fullmatch("[a-f0-9]{64}", revision):
            return Snapshot(self, revision, json.loads(self.origin("commits", revision)))
        return self.snapshot(revision)

    def fork(self, source, new):
        if re.fullmatch("[a-f0-9]{64}", source):
            commit = self._source(source).id
        else:
            commit = self.head(source)[0]
        self.io.cas(_ref(new), None, commit.encode())
        return commit

    def _start(self, branch, expected):
        try:
            current, etag = self.head(branch)
        except Missing:
            current = etag = None
        if current != expected:
            raise Conflict(
                f"{branch} is at {current}, expected {expected}. "
                "Use an explicit base or publish on a new branch."
            )
        return (self.snapshot(current) if current else None), etag

    def _finish(self, branch, previous, etag, entries, message, other=None):
        check_tree(entries)
        index = []
        known = set(previous.ids) if previous else set()
        with uploads(self.io, self.workers) as submit:
            for ref, data in pages(entries):
                index.append(ref)
                if ref[1] not in known:
                    submit(key("pages", ref[1]), data)

        return self._commit(branch, previous, etag, index, message, other)

    def _commit(self, branch, previous, etag, index, message, other=None):
        parents = [previous.id] if previous else []
        if other:
            parents.append(other)
        commit = dict(
            v=1,
            parents=parents,
            time_ns=time.time_ns(),
            message=message,
            nonce=uuid.uuid4().hex,
            pages=index,
        )
        payload = encode(commit)
        h = digest(payload)
        self.io.put(key("commits", h), payload)
        try:
            self.io.cas(_ref(branch), etag, h.encode())
        except Conflict as exc:
            # All objects exist, so losing a race need not lose a workspace.
            raise Conflict(
                f"head changed. To rescue this snapshot, fork {h} to a new branch"
            ) from exc
        return Snapshot(self, h, commit)

    def push(self, branch, source, base=None, message="snapshot"):
        root = Path(source).expanduser().resolve(strict=True)
        if not root.is_dir():
            raise NotADirectoryError(str(source))
        for private in (getattr(self.io.store, "root", None), self.cache.root):
            if private and (private.is_relative_to(root) or root.is_relative_to(private)):
                raise ValueError("source, local store and cache must be separate")
        previous, etag = self._start(branch, base)
        with uploads(self.io, self.workers) as submit:
            packer = Packer(previous.entries if previous else {}, submit)
            entries = scan(root, packer)
            packer.flush()
        return self._finish(branch, previous, etag, entries, message)

    def publish(self, branch, base, entries, dirty, message="workspace"):
        """Seal a mounted overlay. Entries without dirty data reuse old locators."""
        previous, etag = self._start(branch, check_id(base))
        rows = dict(entries)
        with uploads(self.io, self.workers) as submit:
            packer = Packer(previous.entries, submit)
            for name, path in sorted(dirty.items()):
                if rows[check_path(name)]["kind"] != "file":
                    raise ValueError("dirty data must refer to a file")
                content = packer.file(path)
                if rows[name]["size"] != content["size"]:
                    raise ValueError(f"spool size mismatch: {name}")
                rows[name] = dict(rows[name], **content)
            packer.flush()
        return self._finish(branch, previous, etag, rows, message)

    def replace(self, branch, path, local, base):
        """Replace one existing file. A cold writer needs just one metadata page."""
        previous, etag = self._start(branch, check_id(base))
        pos = bisect_right(previous.starts, check_path(path)) - 1
        rows = previous._page(pos)
        if rows.get(path, {}).get("kind") != "file":
            raise ValueError("replace needs an existing regular file")
        local = Path(local)
        st = local.lstat()
        with uploads(self.io, self.workers) as submit:
            packer = Packer(rows, submit)
            content = packer.file(local, expected=st)
            packer.flush()
        rows[path] = dict(rows[path], **content, mtime=st.st_mtime_ns)
        updated = []
        for ref, data in pages(rows):
            if ref[1] != previous.ids[pos]:
                self.io.put(key("pages", ref[1]), data)
            updated.append(ref)
        index = list(previous.commit["pages"])
        index[pos : pos + 1] = updated
        return self._commit(branch, previous, etag, index, "replace " + path)

    def revert(self, branch, revision, base):
        previous, etag = self._start(branch, check_id(base))
        target = self._source(revision)
        return self._finish(branch, previous, etag, target.entries, "restore " + target.id)

    def _ancestors(self, h):
        distances = {}
        pending = deque([(h, 0)])
        while pending:
            current, depth = pending.popleft()
            if current not in distances:
                distances[current] = depth
                pending.extend((p, depth + 1) for p in self.snapshot(current).commit["parents"])
        return distances

    def _merge_base(self, a, b):
        ancestors_a = self._ancestors(a)
        common = ancestors_a.keys() & self._ancestors(b).keys()
        if not common:
            raise Conflict("unrelated histories")
        # Reject criss-cross histories with multiple maximal common ancestors.
        older = set()
        for h in common:
            older.update(self.snapshot(h).commit["parents"])
        candidates = common - older
        if len(candidates) != 1:
            raise Conflict("ambiguous merge base")
        return self.snapshot(candidates.pop())

    def merge(self, branch, source, base):
        left, etag = self._start(branch, check_id(base))
        right = self._source(source)
        old = self._merge_base(left.id, right.id)
        if old.id == right.id:
            return left
        rows, conflicts = dict(left.entries), []
        for _, path in differences(old.entries, right.entries):
            a, b = left.entries.get(path), right.entries.get(path)
            if identity(a) == identity(b):
                continue
            if identity(a) != identity(old.entries.get(path)):
                conflicts.append(path)
            elif b is None:
                rows.pop(path, None)
            else:
                rows[path] = b
        if conflicts:
            raise Conflict("both changed: " + repr(conflicts[:20]))
        try:
            check_tree(rows)
        except Corrupt as exc:
            raise Conflict(f"incompatible directory edits: {exc}") from exc
        return self._finish(branch, left, etag, rows, "merge " + source, other=right.id)
