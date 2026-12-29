"""Measure local saves and subsequent patch publication without mounting a drive.

Run python3 mac/Drive/bench_journal.py for the checkout. This example runs a baseline.

    baseline=$(mktemp -d)
    git archive 52441c9 mac/Drive/{filesystem,journal}.py | tar -x -C "$baseline"
    python3 -IB mac/Drive/bench_journal.py --baseline "$baseline/mac/Drive"

The paired run alternates which implementation goes first in each trial.
Use --fsync-every 1 to request an explicit barrier on each write.
Use --existing to start with an existing 4 KiB SQLite WAL database.
Use --loopback to include a temporary reference gateway and its backing store.
Times include normal SQLite checkpoints. An untimed replay disables automatic
checkpoints to count WAL bytes, including metadata, without frame reuse.
"""

import argparse
import base64
import contextlib
import hashlib
import io
import os
import random
import sqlite3
import statistics
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE.parents[1] / "scripts"), str(HERE.parent / "Tests")]
import astra

SIZE = 8 << 20
WRITES = 192
SEED = 5781


class MemoryRemote:
    """One immutable source and one conditional patch, with no transport latency."""

    origin = token = None

    def __init__(self, original):
        self.pin = "a" * 64
        self.original = original
        self.result = bytearray(original)
        self.sent = 0

    def head(self, ref):
        return self.pin

    def tree(self, ref):
        return {"commit": self.pin, "entries": [
            {"path": "sample", "kind": "file", "size": SIZE, "mode": 0o644,
             "mtime": 1, "content_id": self.pin}
        ]}

    def read(self, pin, path, out, size, start, length):
        if pin != "a" * 64 or path != "sample" or size != SIZE:
            raise AssertionError("Unexpected source")
        out.write(self.original[start:start + length])

    def json(self, route, payload=None, **kwargs):
        if route == "access":
            return {"branch": "main", "subtree": "", "max_upload": SIZE, "patch_max": 4 << 20}
        if (route != "patch" or payload["base"] != self.pin or payload["path"] != "sample"
                or payload["keep"] != SIZE or payload["size"] != SIZE):
            raise AssertionError(f"Expected an in-place patch, got {route}")
        for part in payload["parts"]:
            pos = part["offset"]
            data = base64.b64decode(part["data"], validate=True)
            self.result[pos:pos + len(data)] = data
            self.sent += len(data)
        self.pin = "b" * 64
        return {"commit": self.pin}

    def close(self):
        pass


def drive(folder):
    # Isolate the two sets of filesystem/journal modules, sharing the same CLI.
    with patch.dict(sys.modules), patch.object(sys, "path", [str(folder.resolve()), *sys.path]):
        sys.modules.pop("filesystem", None)
        sys.modules.pop("journal", None)
        from filesystem import FileSystem
        return FileSystem


def trial(backend, args, original, writes, expected, *, measure_wal=False):
    with tempfile.TemporaryDirectory(prefix="astra-bench-") as tmp, contextlib.ExitStack() as stack:
        root = Path(tmp).resolve()
        folder = root / "journal"
        folder.mkdir(mode=0o700)
        if args.existing:
            path = folder / "writes.sqlite"
            path.touch(mode=0o600)
            db = sqlite3.connect(path)
            db.execute("PRAGMA page_size=4096")
            db.execute("PRAGMA auto_vacuum=FULL")
            db.execute("PRAGMA journal_mode=WAL")
            db.close()
        if args.loopback:
            from test_workspace_api import gateway
            port = stack.enter_context(gateway(root, dict(os.environ)))
            token = (root / "tokens/agent.token").read_text().strip()
            remote = astra.Gateway.session(f"http://127.0.0.1:{port}", token)
            stack.callback(remote.close)
            payload = {"branch": "main", "base": remote.head("main"), "message": "Seed fixture",
                       "path": "sample", "size": SIZE, "sha256": hashlib.sha256(original).hexdigest()}
            with contextlib.redirect_stderr(io.StringIO()):
                astra.transfer(remote, io.BytesIO(original), payload, lambda: None)
        else:
            remote = MemoryRemote(original)
            stack.enter_context(patch.object(astra.Gateway, "session", return_value=remote))
        with contextlib.closing(backend(remote, "main", folder)) as fs:
            ino = fs.lookup(1, "sample")
            db = fs.journal.db
            if (db.execute("PRAGMA synchronous").fetchone() != (2,)
                    or db.execute("PRAGMA fullfsync").fetchone() != (1,)):
                raise AssertionError("Expected FULL durability")
            if measure_wal:
                db.execute("PRAGMA wal_autocheckpoint=0")
                db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
            start = time.perf_counter()
            for n, (offset, data) in enumerate(writes, 1):
                if fs.write(ino, offset, data) != len(data):
                    raise AssertionError("Short write")
                if n % args.fsync_every == 0 or n == len(writes):
                    fs.fsync(ino)
            saved = time.perf_counter()
            status = fs.status()
            if status["pending"] != 1:
                raise AssertionError("Missing pending save")
            if measure_wal:
                wal = Path(str(fs.journal.path) + "-wal").stat().st_size
                for pos in range(0, SIZE, 1 << 20):
                    if fs.read(ino, pos, 1 << 20) != expected[pos:pos + (1 << 20)]:
                        raise AssertionError("Local read differs from the reference")
                return wal, db.execute("PRAGMA page_size").fetchone()[0]
            publishing = time.perf_counter()
            published = fs.synchronize(force=True)
            done = time.perf_counter()
            if args.loopback:
                result = io.BytesIO()
                remote.read(remote.head("main"), "sample", result, SIZE, 0, SIZE)
                body, sent = result.getvalue(), remote.json("meter")["patch_bytes"]
            else:
                body, sent = remote.result, remote.sent
            if not published or fs.status()["pending"] or body != expected or not sent:
                raise AssertionError("Publication differs from the reference")
            return (saved - start) * 1000, (done - publishing) * 1000, sent, status["received"]


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--baseline", type=Path, help="directory with old filesystem.py and journal.py")
    parser.add_argument("--existing", action="store_true")
    parser.add_argument("--loopback", action="store_true")
    parser.add_argument("--trials", type=int, default=7)
    parser.add_argument("--fsync-every", type=int, default=WRITES)
    args = parser.parse_args()
    if args.trials < 1 or not 1 <= args.fsync_every <= WRITES:
        parser.error(f"Use positive trial count and fsync interval in [1, {WRITES}]")
    backends = {"current": drive(HERE)}
    if args.baseline:
        if not all((args.baseline / name).is_file() for name in ("filesystem.py", "journal.py")):
            parser.error("Missing filesystem.py or journal.py in --baseline")
        backends = {"baseline": drive(args.baseline), **backends}
    print("Loopback gateway" if args.loopback else "In-memory remote")
    print(f"{WRITES} random writes on {SIZE >> 20} MiB, seed {SEED}, fsync every "
          f"{args.fsync_every}, median of {args.trials} trials after one warmup")
    for block in (4096, 16384):
        rng = random.Random(SEED)
        original = rng.randbytes(SIZE)
        expected = bytearray(original)
        writes = []
        for _ in range(WRITES):
            offset = rng.randrange(SIZE // block) * block
            data = rng.randbytes(block)
            writes.append((offset, data))
            expected[offset:offset + block] = data
        workload = args, original, writes, expected
        timings = {name: [] for name in backends}
        for i in range(args.trials + 1):
            for name in (backends if i % 2 else reversed(backends)):
                result = trial(backends[name], *workload)
                if i:
                    timings[name].append(result)
        for name, backend in backends.items():
            local, publication, sent, received = map(statistics.median, zip(*timings[name]))
            wal, page = trial(backend, *workload, measure_wal=True)
            print(f"{block >> 10} KiB {name}  local {local:.2f} ms  publication {publication:.2f} ms  "
                  f"read {received:.0f} bytes  patch {sent:.0f} bytes  "
                  f"WAL {wal} bytes ({wal / (block * WRITES):.2f}x, page {page})")


if __name__ == "__main__":
    main()
