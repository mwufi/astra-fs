"""Verified content cache. Branch heads never go through this cache."""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import os
import re
import tempfile
import threading
from collections import Counter, OrderedDict
from pathlib import Path


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def check_id(key: str) -> str:
    if not isinstance(key, str) or not re.fullmatch("[a-f0-9]{64}", key):
        raise ValueError("expected a full SHA-256 digest")
    return key


class Corrupt(OSError):
    """An object did not match its expected bytes or schema."""


class Meter:
    """Count successful logical object operations, including mutable ref reads."""

    def __init__(self, store):
        self.store = store
        self.lock = threading.Lock()
        self.counts = Counter()

    def count(self, **fields):
        with self.lock:
            self.counts.update(fields)

    def get(self, key, offset=0, length=None):
        data = self.store.get(key, offset, length)
        self.count(
            gets=1,
            get_bytes=len(data),
            ranges=int(length is not None),
            **{key.split("/")[0] + "_gets": 1},
        )
        return data

    def read_ref(self, key):
        data, tag = self.store.read_ref(key)
        self.count(gets=1, get_bytes=len(data), refs_gets=1)
        return data, tag

    def put(self, key, value):
        self.store.put(key, value)
        self.count(puts=1, put_bytes=len(value), **{key.split("/")[0] + "_puts": 1})

    def cas(self, key, expected, value):
        tag = self.store.cas(key, expected, value)
        self.count(puts=1, put_bytes=len(value), refs_puts=1)
        return tag


class Cache:
    """Bounded in-process LRU plus optional private disk cache with striped locks."""

    def __init__(self, root=None, ram=128 << 20, disk=1024 << 20):
        self.ram = ram
        self.disk = disk
        self.root = Path(root).expanduser().resolve() / "drift-v1" if root and disk else None
        self.size = 0
        self._hits = 0
        self.new_bytes = 0
        self.hot = OrderedDict()
        self.lock = threading.Lock()
        self.gates = [threading.Lock() for _ in range(256)]
        if self.root:
            self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
            if self.root.is_symlink() or self.root.stat().st_mode & 0o077:
                raise PermissionError(f"expected a private cache directory: {self.root}")
            self.trim()

    def _remember(self, key, data):
        if len(data) <= self.ram:
            with self.lock:
                self.size -= len(self.hot.pop(key, b""))
                self.hot[key] = data
                self.size += len(data)
                while self.size > self.ram:
                    self.size -= len(self.hot.popitem(last=False)[1])
        return data

    @property
    def hits(self):
        """Verified cache lookups that returned bytes, including metadata and frames."""
        with self.lock:
            return self._hits

    def peek(self, key):
        check_id(key)
        with self.lock:
            if key in self.hot:
                self.hot.move_to_end(key)
                self._hits += 1
                return self.hot[key]
        if self.root:
            path = self.root / key
            try:
                data = path.read_bytes()
            except FileNotFoundError:
                return None
            if digest(data) != key:
                return None  # The next loader replaces a damaged entry atomically.
            with self.lock:
                self._hits += 1
            with contextlib.suppress(FileNotFoundError):
                os.utime(path, follow_symlinks=False)
            return self._remember(key, data)
        return None

    def get(self, key, fetch):
        known = self.peek(key)
        if known is not None:
            return known
        with self.gates[int(key[:2], 16)], contextlib.ExitStack() as stack:
            if self.root:
                handle = stack.enter_context((self.root / ("lock-" + key[:2])).open("ab"))
                fcntl.flock(handle, fcntl.LOCK_EX)
            known = self.peek(key)
            if known is not None:
                return known
            data = fetch()
            if digest(data) != key:
                raise Corrupt(f"object failed SHA-256 verification: {key}")
            if self.root and len(data) <= self.disk:
                with tempfile.NamedTemporaryFile(dir=self.root, delete=False) as tmp:
                    stack.callback(Path(tmp.name).unlink, missing_ok=True)
                    tmp.write(data)
                os.replace(tmp.name, self.root / key)
                with self.lock:
                    self.new_bytes += len(data)
                    # Amortize scans. The disk limit is soft between passes.
                    if self.new_bytes >= min(32 << 20, self.disk // 4):
                        self.trim()
            return self._remember(key, data)

    def trim(self):
        if not self.root:
            return
        items = []
        for p in self.root.iterdir():
            if re.fullmatch("[a-f0-9]{64}", p.name):
                with contextlib.suppress(FileNotFoundError):
                    st = p.stat()
                    items.append((st.st_mtime_ns, st.st_size, p))
        used = sum(row[1] for row in items)
        if used > self.disk:
            for _, n, path in sorted(items):
                path.unlink(missing_ok=True)
                used -= n
                if used <= self.disk:
                    break
        self.new_bytes = 0
