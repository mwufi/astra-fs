"""Run with python3 -IB tests/bench_read_contention.py. No mount, network or native binary.

Park a cold miss, then read a different prewarmed file through the same object.
A failed try-acquire or a completed warm read releases the cold fetch.
Timeouts only guard against hangs. Both outcomes are valid diagnostic results.
"""

import hashlib
import itertools
import json
import os
import sys
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "mac/Drive"), str(ROOT / "scripts"), str(ROOT)]
import astra
import nfs
from bridges import mount
from filesystem import FileSystem
from nfs import _opaque, _q, _u

PIN = "a" * 64
DATA = {"warm": bytes(range(256)) * 512, "cold": bytes(reversed(range(256))) * 512}
OFFSET, COUNT = 17, 64 << 10


class Gate:
    def __init__(self):
        self.entered = threading.Event()
        self.release = threading.Event()
        self.fetches = []

    def fetch(self, path, offset, length):
        self.fetches.append(path)
        if path == "cold":
            self.entered.set()
            if not self.release.wait(10):
                raise TimeoutError("cold fetch not released")
        return DATA[path][offset:offset + length]


class WatchLock:
    """Preserve the actual lock, observing a failed try-acquire before waiting."""

    def __init__(self, lock, gate):
        self.lock, self.gate = lock, gate

    def __enter__(self):
        if not self.lock.acquire(False):
            self.gate.release.set()
            self.lock.acquire()
        return self

    def __exit__(self, *exc):
        self.lock.release()


def probe(stage, gate, read, owner, field="lock"):
    def checked(path):
        if read(path) != DATA[path][OFFSET:OFFSET + COUNT]:
            raise AssertionError(f"{stage}: wrong bytes for {path}")

    checked("warm")
    with ThreadPoolExecutor(max_workers=1) as worker:
        cold = worker.submit(checked, "cold")
        try:
            if not gate.entered.wait(5):
                if cold.done():
                    cold.result()
                raise TimeoutError(f"{stage}: cold read never entered the backend")
            # Only the second caller is instrumented. The cold caller has
            # already entered its lock contexts with the original objects.
            with patch.object(owner, field, WatchLock(getattr(owner, field), gate)):
                checked("warm")
            contended = gate.release.is_set()
        finally:
            gate.release.set()
        cold.result()
    if gate.fetches != ["warm", "cold"]:
        raise AssertionError(f"{stage}: expected one backend fetch per file, got {gate.fetches}")
    return {"stage": stage, "warm_contended": contended, "backend_fetches": gate.fetches}


def snapshot():
    gate = Gate()
    entries = {
        p: {"size": len(b), "chunks": [(hashlib.sha256(b).hexdigest(), len(b), None, 0, len(b), [])]}
        for p, b in DATA.items()
    }
    with patch.object(mount, "_Stream") as stream:
        stream.return_value = Mock(id=PIN, entries=entries, read=gate.fetch)
        with closing(mount.Snapshot(None, PIN)) as view:

            def read(path):
                return view.read(path, OFFSET, COUNT)

            return probe("Snapshot.read", gate, read, view, "_lock")


def filesystem():
    gate = Gate()
    api = Mock()
    api.json.return_value = {"branch": "*", "subtree": None, "max_upload": 1 << 20}
    entries = [
        dict(path=p, kind="file", size=len(b), mode=0o600, mtime=1, content_id=str(i) * 64)
        for i, (p, b) in enumerate(DATA.items())
    ]
    api.tree.return_value = {"commit": PIN, "entries": entries}

    def get(pin, path, out, size, start, length):
        if pin != PIN or size != len(DATA[path]):
            raise AssertionError("wrong pinned range")
        out.write(gate.fetch(path, start, length))

    api.read = get
    with tempfile.TemporaryDirectory() as tmp, patch.object(astra.Gateway, "session"):
        with closing(FileSystem(api, PIN, Path(tmp).resolve())) as fs:
            inos = {p: fs.lookup(1, p) for p in DATA}

            def read(path):
                return fs.read(inos[path], OFFSET, COUNT)

            return probe("FileSystem.read", gate, read, fs)


class Memory:
    """Control and NFS backend. The cache lock does not span the gated fetch."""

    paths = {2: "warm", 3: "cold"}

    def __init__(self, gate):
        self.gate = gate
        self.lock = threading.Lock()
        self.cache = {}

    def getattr(self, ino):
        return dict(kind="file", size=len(DATA[self.paths[ino]]), mode=0o600, mtime=1)

    def read(self, ino, offset, count):
        key = ino, offset, count
        with self.lock:
            if key in self.cache:
                return self.cache[key]
        data = self.gate.fetch(self.paths[ino], offset, count)
        with self.lock:
            self.cache[key] = data
        return data


def protocol(*, control=False):
    gate = Gate()
    fs = Memory(gate)
    inos = {p: i for i, p in fs.paths.items()}
    if control:
        return probe("memory control", gate, lambda p: fs.read(inos[p], OFFSET, COUNT), fs)

    rpc = nfs._Protocol(fs, False, ROOT)
    ids = itertools.count(1)
    creds = _u(0) + _opaque(b"local") + _u(os.geteuid(), os.getegid(), 0)

    def read(path):
        xid, ino = next(ids), inos[path]
        call = _u(xid, 0, 2, nfs._NFS, 3, 6, 1) + _opaque(creds) + _u(0, 0)
        reply = rpc.request(call + _opaque(rpc.handle(ino)) + _q(OFFSET) + _u(COUNT))
        prefix = _u(xid, 1, 0, 0, 0, 0, 0) + rpc._post(ino) + _u(COUNT, 0, COUNT)
        if not reply.startswith(prefix):
            raise AssertionError("invalid NFS READ reply")
        return reply[len(prefix):]

    return probe("_Protocol.request(READ)", gate, read, rpc)


if __name__ == "__main__":
    print(json.dumps([protocol(control=True), snapshot(), filesystem(), protocol()], indent=2))
