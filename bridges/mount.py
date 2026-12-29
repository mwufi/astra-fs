"""Serve a pinned Blood revision through the existing Linux FUSE bindings.

From the checkout root, after building the native binary, run:

    python3 bridges/mount.py --bin ./drift --store ./bucket mount main ./mnt
    python3 bridges/mount.py --bin ./drift --store ./bucket mount main ./mnt --spool ./pending
    python3 bridges/mount.py --bin ./drift --store ./bucket recover ./pending rescue

The host only maps syscalls onto an overlay. Blood handles the object format,
range reads and conditional publication through its serve and seal commands.
A file or directory fsync checkpoints local data and names. Only clean unmount
publishes remotely. A failed seal retains the spool and pending.json for recovery.
"""

from __future__ import annotations

import argparse
import contextlib
import errno
import hashlib
import json
import os
import re
import select
import signal
import struct
import subprocess
import sys
import threading
import time
from array import array
from bisect import bisect_right
from collections import OrderedDict
from functools import lru_cache
from itertools import accumulate
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from reference.driftfs.layout import FRAME, check_tree

ID = re.compile(r"[0-9a-f]{64}")
MAX_READ = 1 << 20
MAX_SMALL_FILES = 2048
MAX_SMALL_SIZE = 16 << 10
MAX_SMALL_RANGES = 64  # reader_small.blood small_plan
MAX_FRAMES = 512
MAX_SCANS = 8
MAX_INDEX = 512 << 20
HELLO = struct.Struct("<8s64sQ")
REQUEST = struct.Struct("<QQQ")
LENGTH = struct.Struct("<Q")


def revision_id(raw: bytes) -> str:
    value = raw.decode("ascii").strip()
    if not ID.fullmatch(value):
        raise ValueError("expected exactly one Blood commit ID")
    return value


class Engine:
    reader_stderr = None
    stream_reads = False

    def __init__(self, binary, store):
        self.binary = Path(binary).expanduser().resolve(strict=True)
        self.store = str(store)

    def command(self, stats=False):
        cmd = [str(self.binary), "--store", self.store]
        if stats:
            cmd.append("--stats")
        return cmd

    def run(self, *args, stats=False):
        result = subprocess.run(
            [*self.command(stats), *args],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            check=True,
        )
        return result.stdout

    def seal(self, spool, branch):
        if ID.fullmatch(branch):
            raise ValueError("a writable mount needs a branch")
        return revision_id(self.run("seal", "--", branch, str(spool)))


class _Stream:
    """One serial request in flight. A broken pipe invalidates the entire session."""

    def __init__(self, engine, revision, prefetch_packs, stats, timeout, batch_small=False):
        self.batch_small = batch_small
        self.timeout = timeout
        cmd = [*engine.command(stats), "serve"]
        if prefetch_packs:
            cmd.append("--prefetch-packs")
        if batch_small:
            cmd.append("--batch-small")
        # A private process group lets us terminate a stalled SDK child as well.
        self.process = subprocess.Popen(
            [*cmd, "--", revision],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=engine.reader_stderr,
            bufsize=0,
            start_new_session=True,
        )
        try:
            if batch_small:
                # A 2,048-row request can exceed the pipe capacity.
                os.set_blocking(self.process.stdin.fileno(), False)
            self.poll = select.poll()
            self.poll.register(self.process.stdout, select.POLLIN)
            deadline = time.monotonic() + timeout
            magic, raw, size = HELLO.unpack(self._receive(HELLO.size, deadline))
            if magic != b"DRIFT/1\n" or not 0 < size <= MAX_INDEX:
                raise ValueError("invalid reader handshake or oversized index")
            self.id = revision_id(raw)
            if ID.fullmatch(revision) and revision != self.id:
                raise ValueError("reader opened the wrong commit")
            self.entries = json.loads(self._receive(size, deadline))
            if not isinstance(self.entries, dict):
                raise OSError(errno.EIO, "invalid reader index")
            check_tree(self.entries)
            # JSON preserves the native encoder's sorted row order. No path
            # delimiters, escaping rules or repeated string lookups on the wire.
            self.rows = {name: i for i, name in enumerate(self.entries)}
        except BaseException:
            self.abort()
            raise

    def _receive(self, count, deadline):
        data = bytearray()
        while len(data) < count:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not self.poll.poll(max(1, int(remaining * 1000))):
                raise TimeoutError("Blood reader stalled")
            chunk = self.process.stdout.read(min(count - len(data), MAX_READ))
            if not chunk:
                raise OSError(errno.EIO, "unexpected EOF from Blood reader")
            data.extend(chunk)
        return data

    def read(self, path, offset, length):
        return self._exchange(REQUEST.pack(self.rows[path], offset, length), length)

    def read_small(self, paths, length):
        if not self.batch_small:
            raise ValueError("batch reads disabled")
        request = struct.pack(f"<QQQ{len(paths)}Q", (1 << 64) - 1, len(paths), length,
                              *(self.rows[path] for path in paths))
        return self._exchange(request, length)

    def _send(self, request, deadline):
        pending = memoryview(request)
        fd = self.process.stdin.fileno()
        while pending:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Blood reader stalled")
            try:
                sent = os.write(fd, pending)
            except BlockingIOError:
                poll = select.poll()
                poll.register(fd, select.POLLOUT)
                poll.poll(max(1, int(remaining * 1000)))
                continue
            if not sent:
                raise OSError(errno.EIO, "incomplete Blood request")
            pending = pending[sent:]

    def _exchange(self, request, length):
        try:
            deadline = time.monotonic() + self.timeout
            if self.batch_small:
                self._send(request, deadline)
            elif self.process.stdin.write(request) != len(request):
                raise OSError(errno.EIO, "incomplete Blood request")
            (size,) = LENGTH.unpack(self._receive(LENGTH.size, deadline))
            if size:
                if size != length:
                    raise OSError(errno.EIO, "invalid Blood response size")
                return bytes(self._receive(size, deadline))
        except OSError as exc:
            self.abort()
            raise OSError(errno.EIO, f"Blood range reader failed: {exc}") from exc
        # Integrity failure. The framing remains intact, so later requests
        # can still use this process.
        raise OSError(errno.EIO, "Blood could not verify the requested range")

    def abort(self):
        child, self.process = self.process, None
        if child is not None:
            try:
                os.killpg(child.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            except PermissionError as exc:
                # On Darwin the group may already be unsignalable while
                # waitpid(WNOHANG) still sees an exiting reader. Keep stdin
                # open here so a genuinely live reader stays distinguishable.
                if exc.errno != errno.EPERM:
                    raise
                try:
                    child.wait(timeout=0.1)
                except subprocess.TimeoutExpired:
                    raise exc from None
            finally:
                child.stdin.close()
                child.stdout.close()
                child.wait(timeout=5)

    def close(self):
        child = self.process
        if child is None:
            return
        child.stdin.close()
        try:
            status = child.wait(timeout=5)
        except subprocess.TimeoutExpired as exc:
            self.abort()
            raise OSError(errno.EIO, "Blood reader did not stop") from exc
        child.stdout.close()
        self.process = None
        if status:
            raise OSError(errno.EIO, f"Blood reader exited with status {status}")


class VerifiedFrames:
    """One bounded memory cache per workspace. Never cache names or mutable refs."""

    def __init__(self):
        self.blocks = OrderedDict()
        self.lock = threading.Lock()

    def get(self, key):
        with self.lock:
            data = self.blocks.get(key)
            if data is not None:
                self.blocks.move_to_end(key)
            return data

    def install(self, frames):
        # A native whole-chunk read can validate the chunk without checking
        # each constituent frame. Validate all keys before sharing any slice.
        for (digest, size), data in frames:
            if len(data) != size or hashlib.sha256(data).hexdigest() != digest:
                raise OSError(errno.EIO, "frame does not match the pinned index")
        with self.lock:
            for key, data in frames:
                self.blocks[key] = data
                self.blocks.move_to_end(key)
                if len(self.blocks) > MAX_FRAMES:
                    self.blocks.popitem(last=False)

    def clear(self):
        with self.lock:
            self.blocks.clear()


class UnsupportedSmallLayout(Exception):
    """A valid selection cannot use the native small-file protocol."""


def _too_many_small_ranges(chunks):
    # Count connected spans only. Native planning, reads and verification
    # stay authoritative. A native zero reply is never a layout signal.
    if len(chunks) <= MAX_SMALL_RANGES:
        return False
    prior = None
    count = 0
    for _, size, pack, start, total, _ in sorted(chunks, key=lambda loc: (loc[2], loc[3])):
        if pack != prior:
            prior, length, end = pack, total, -1
        elif total != length:
            raise OSError(errno.EIO, "inconsistent pack length")
        if start > end:
            count += 1
        end = max(end, start + size)
    return count > MAX_SMALL_RANGES


class Snapshot:
    def __init__(
        self,
        engine,
        revision,
        *,
        prefetch_packs=False,
        stats=False,
        legacy_reader=False,
        timeout=120,
        frames=None,
        batch_small=False,
    ):
        if batch_small and legacy_reader:
            raise ValueError("batch reads require the persistent reader")
        if prefetch_packs and legacy_reader:
            raise ValueError("pack prefetch requires the persistent reader")
        self.engine = engine
        self.stats = stats
        self._lock = threading.Lock()
        self._closed = False
        self._options = (prefetch_packs, stats, timeout, batch_small)
        if legacy_reader:
            self.reader = None
            self.id = (
                revision
                if ID.fullmatch(revision)
                else revision_id(engine.run("head", "--", revision, stats=stats))
            )
            self.entries = json.loads(engine.run("index", self.id, stats=stats))
            check_tree(self.entries)
        else:
            self.reader = _Stream(engine, revision, *self._options)
            self.id, self.entries = self.reader.id, self.reader.entries
        self._scans = OrderedDict()
        self._own_frames = frames is None
        self._frames = VerifiedFrames() if frames is None else frames
        self._on_frame_hit = getattr(engine, "on_frame_hit", None)
        self._bounds = lru_cache(maxsize=64)(self._chunk_bounds)

    def close(self):
        with self._lock:
            self._closed = True
            if self._own_frames:
                self._frames.clear()
            self._bounds.cache_clear()
            if self.reader is not None:
                self.reader.close()

    def _chunk_bounds(self, path):
        sizes = (loc[1] for loc in self.entries[path]["chunks"])
        return array("Q", accumulate(sizes, initial=0))

    def _stream(self):
        if self.reader.process is None:
            # A previous transport error was reported to the caller. Reopen
            # only the pinned ID, even if someone has advanced this branch.
            self.reader = _Stream(self.engine, self.id, *self._options)
        return self.reader

    def read_small(self, paths, *, report_layout=False):
        """Return a verified concatenation without populating the frame cache."""
        if self.reader is None or not self.reader.batch_small:
            raise ValueError("batch reads disabled")
        if not 1 <= len(paths) <= MAX_SMALL_FILES or len(set(paths)) != len(paths):
            raise ValueError("expected distinct paths")
        length = 0
        chunks = []
        for path in paths:
            entry = self.entries.get(path)
            if not entry or entry["kind"] != "file":
                raise FileNotFoundError("file unavailable")
            length += entry["size"]
            if entry["size"] > MAX_SMALL_SIZE or length > MAX_READ:
                raise OverflowError("batch exceeds size limits")
            if not entry["size"] or not entry["chunks"]:
                raise ValueError("expected nonempty files")
            if len(entry["chunks"]) == 1:
                chunks.append(entry["chunks"][0])
            elif not report_layout:
                raise ValueError("expected single-chunk files")
        # The pinned index alone determines eligibility. Decline a valid
        # selection without waiting for unrelated I/O on the reader pipe.
        if self._closed:
            raise OSError(errno.EBADF, "snapshot is closed")
        if report_layout and (len(chunks) != len(paths) or _too_many_small_ranges(chunks)):
            raise UnsupportedSmallLayout
        with self._lock:
            if self._closed:
                raise OSError(errno.EBADF, "snapshot is closed")
            return self._stream().read_small(paths, length)

    def _fetch(self, path, offset, length):
        if self.reader is not None:
            return self._stream().read(path, offset, length)
        try:
            block = self.engine.run(
                "cat",
                "--offset",
                str(offset),
                "--length",
                str(length),
                "--",
                self.id,
                path,
                stats=self.stats,
            )
        except subprocess.CalledProcessError as exc:
            raise OSError(errno.EIO, "Blood range read failed") from exc
        if len(block) != length:
            raise OSError(errno.EIO, "short or oversized Blood range read")
        return block

    def _frame_key(self, path, index, pos):
        chunk = self.entries[path]["chunks"][index]
        offset = pos - self._bounds(path)[index]
        digest = chunk[5][offset // FRAME] if chunk[5] else chunk[0]
        return digest, min(FRAME, chunk[1] - offset)

    def _window(self, path, offset, end, size):
        # A Mac volume asks for logical pages. Storage frame boundaries
        # restart at each content-defined chunk and can fall between pages.
        if not getattr(self.engine, "stream_reads", False) or size < MAX_READ:
            return end
        with self._frames.lock:
            # Interleaved clips share a snapshot. A seek resets only its path.
            prev = self._scans.pop(path, None)
            if end - offset != FRAME or offset % FRAME:
                return end
            if prev and prev[0] == offset:
                remaining = max(0, prev[1] - 1)
            else:
                # Batch on page three for a fresh file start, four after a seek.
                remaining = 2 if prev is None and offset == 0 else 3
            self._scans[path] = end, remaining
            if len(self._scans) > MAX_SCANS:
                self._scans.popitem(last=False)
        # Fill to the next MiB boundary, stopping at cached data or a chunk end.
        return end if remaining else min(size, offset + MAX_READ - offset % MAX_READ)

    def _fill(self, path, start, end, chunk_start, chunk_end):
        """Read adjacent missing frames in one bounded, verified native reply."""
        count = min(MAX_READ // FRAME, (end - start + FRAME - 1) // FRAME)
        stop = min(chunk_end, start + count * FRAME)
        # A patch can split a run into individual frame-sized chunks. Keep
        # that grid intact and let Blood split misses by physical pack offset.
        if self.reader is not None and chunk_end - chunk_start == FRAME and count > 1:
            bounds = self._bounds(path)
            index = bisect_right(bounds, chunk_end)
            for boundary in bounds[index : index + count - 1]:
                if boundary - stop != FRAME:
                    break
                stop = boundary
        # Blood switches to whole-chunk I/O at half a chunk. Avoid fetching
        # the entire chunk for each batch when splitting a partial read.
        size = chunk_end - chunk_start
        if size // 2 <= stop - start < size:
            sparse_frames = max(1, (size // 2 - 1) // FRAME)
            stop = min(stop, start + sparse_frames * FRAME)
        bounds = self._bounds(path)
        keys = []
        for pos in range(start, stop, FRAME):
            key = self._frame_key(path, bisect_right(bounds, pos) - 1, pos)
            if keys and self._frames.get(key) is not None:
                stop = pos
                break
            keys.append(key)
        block = self._fetch(path, start, stop - start)
        frames = [(key, block[i * FRAME:(i + 1) * FRAME]) for i, key in enumerate(keys)]
        self._frames.install(frames)
        # Keep the requested frame even if another reader evicts it immediately.
        return frames[0][1]

    def read(self, path, offset, length):
        size = self.entries[path]["size"]
        if offset < 0 or length < 0:
            raise OSError(errno.EINVAL, "negative file range")
        if self._closed:
            raise OSError(errno.EBADF, "snapshot is closed")
        end = min(size, offset + length)
        window = self._window(path, offset, end, size)
        # The immutable index and verified cache need no access to the reader pipe.
        # A warm read can finish while an unrelated range is waiting for storage.
        bounds = self._bounds(path)
        index = bisect_right(bounds, offset) - 1
        result = bytearray()
        while offset < end:
            pos = offset - (offset - bounds[index]) % FRAME
            key = self._frame_key(path, index, pos)
            frame = self._frames.get(key)
            if frame is None:
                with self._lock:
                    if self._closed:
                        raise OSError(errno.EBADF, "snapshot is closed")
                    frame = self._frames.get(key)
                    if frame is None:
                        frame = self._fill(path, pos, window, bounds[index], bounds[index + 1])
            elif self._on_frame_hit is not None:
                self._on_frame_hit()
            result.extend(frame[offset - pos:end - pos])
            offset = pos + len(frame)
            if offset == bounds[index + 1]:
                index += 1
        return bytes(result)


def mount(engine, revision, mountpoint, spool=None, **reader_options):
    if spool and ID.fullmatch(revision):
        raise ValueError("a writable mount needs a branch")
    target = Path(mountpoint).resolve(strict=True)
    if engine.binary.is_relative_to(target):
        raise ValueError("the executable cannot be inside its own mount")
    cache = os.getenv("DRIFT_CACHE")
    if cache and Path(cache).resolve().is_relative_to(target):
        raise ValueError("keep DRIFT_CACHE outside the mount")
    if "://" not in engine.store:
        root = Path(engine.store).expanduser().resolve()
        if target.is_relative_to(root) or root.is_relative_to(target):
            raise ValueError("the mount and the store must be separate")
        if spool and Path(spool).resolve().is_relative_to(root):
            raise ValueError("keep the spool outside the store")
    # The desktop gateway shares the reader without shipping the Linux overlay.
    from reference.driftfs import mount as fuse

    with contextlib.closing(Snapshot(engine, revision, **reader_options)) as view:
        print(f"pinned {view.id}", file=sys.stderr, flush=True)

        def publish(_entries, _dirty):
            view.close()
            print(engine.seal(spool, revision), flush=True)

        fuse.mount(view, str(target), spool, publish if spool else None)


def main(argv=None):
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--bin", required=True, help="path to the Blood executable")
    parser.add_argument("--store", required=True)
    sub = parser.add_subparsers(dest="action", required=True)
    serve = sub.add_parser("mount", help="serve a foreground mount")
    serve.add_argument("revision")
    serve.add_argument("mountpoint")
    serve.add_argument("--spool", help="enable writes, using a new private directory")
    mode = serve.add_mutually_exclusive_group()
    mode.add_argument(
        "--prefetch-packs",
        action="store_true",
        help="retain one shared pack up to 4 MiB for dense reads",
    )
    mode.add_argument(
        "--legacy-reader",
        action="store_true",
        help="run a separate cat for each miss for comparison",
    )
    serve.add_argument(
        "--stats", action="store_true", help="emit native reader I/O counters on stderr at exit"
    )
    rescue = sub.add_parser("recover", help="retry a failed seal from a trusted spool")
    rescue.add_argument("spool")
    rescue.add_argument("branch")
    options = parser.parse_args(argv)
    try:
        engine = Engine(options.bin, options.store)
        if options.action == "recover":
            spool = Path(options.spool).resolve(strict=True)
            info = spool.stat()
            if info.st_uid != os.geteuid() or info.st_mode & 0o077:
                raise ValueError("expected a private spool owned by this user")
            from reference.driftfs.journal import recovery

            with recovery(spool):
                print(engine.seal(spool, options.branch))
        else:
            mount(
                engine,
                options.revision,
                options.mountpoint,
                options.spool,
                prefetch_packs=options.prefetch_packs,
                legacy_reader=options.legacy_reader,
                stats=options.stats,
            )
    except subprocess.CalledProcessError as exc:
        print(f"Blood command {exc.cmd[3]!r} failed", file=sys.stderr)
        return exc.returncode if exc.returncode > 0 else 1
    except (OSError, ValueError, RuntimeError, KeyError) as exc:
        print(f"drift mount: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
