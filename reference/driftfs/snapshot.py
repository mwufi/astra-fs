"""Pinned views, path lookup, sparse verified reads and dense restoration."""

from __future__ import annotations

import json
import os
import shutil
from bisect import bisect_right
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from functools import cached_property
from pathlib import Path

from .cache import Corrupt, check_id, digest
from .layout import FRAME, check_path, check_tree, decode_page, key


def parallel(workers, fn, things):
    """Ordered map with a bounded window, including on Python before 3.14."""
    with ThreadPoolExecutor(workers) as pool:
        pending = deque()
        for item in things:
            pending.append(pool.submit(fn, item))
            if len(pending) >= workers:
                yield pending.popleft().result()
        while pending:
            yield pending.popleft().result()


class Snapshot:
    def __init__(self, repo, commit_id, commit):
        self.repo = repo
        self.id = commit_id
        self.commit = commit
        if commit["v"] != 1:
            raise Corrupt("unsupported format")
        self.starts = [check_path(p) for p, _ in commit["pages"]]
        self.ids = [check_id(h) for _, h in commit["pages"]]
        if not self.starts or self.starts[0] != "" or sorted(set(self.starts)) != self.starts:
            raise Corrupt("invalid page index")

    def _page(self, i, *, verify=False):
        load = self.repo.origin if verify else self.repo.blob
        rows = decode_page(load("pages", self.ids[i]))
        if next(iter(rows)) != self.starts[i] or (
            i + 1 < len(self.starts) and next(reversed(rows)) >= self.starts[i + 1]
        ):
            raise Corrupt("page does not match index")
        return rows

    @cached_property
    def entries(self):
        rows = {}
        for page in parallel(self.repo.workers, self._page, range(len(self.ids))):
            rows.update(page)
        check_tree(rows)
        return rows

    def entry(self, path):
        check_path(path)
        rows = self.__dict__.get("entries")
        if rows is None:
            rows = self._page(bisect_right(self.starts, path) - 1)
        if path not in rows:
            raise FileNotFoundError(path)
        return rows[path]

    def _piece(self, item):
        (chunk_id, n, pack, off, total, frames), lo, hi = item
        cache = self.repo.cache
        data = cache.peek(pack)
        if data is not None:
            if len(data) != total:
                raise Corrupt("bad pack length")
            return self._slice(data, off, n, chunk_id, lo, hi)
        data = cache.peek(chunk_id)
        if data is not None:
            if len(data) != n:
                raise Corrupt("bad chunk length")
            return data[lo:hi]

        def extent(h, start, count):
            block = cache.get(h, lambda: self.repo.io.get(key("packs", pack), start, count))
            if len(block) != count:
                raise Corrupt("bad extent length")
            return block

        if frames and hi - lo < n // 2:
            # Sparse reads verify the smallest aligned region(s) they touch.
            pieces = []
            for j in range(lo // FRAME, (hi - 1) // FRAME + 1):
                start = j * FRAME
                frame = extent(frames[j], off + start, min(FRAME, n - start))
                pieces.append(frame[max(0, lo - start) : hi - start])
            return b"".join(pieces)

        # A history of misses says nothing about the next request's coverage.
        return extent(chunk_id, off, n)[lo:hi]

    @staticmethod
    def _slice(data, off, n, chunk_id, lo, hi):
        # Check small locators even on partial reads from a verified pack.
        # Avoid rehashing MiBs on every small pread of a framed chunk.
        view = memoryview(data)[off : off + n]
        if len(view) != n or ((n <= FRAME or (lo == 0 and hi == n)) and digest(view) != chunk_id):
            raise Corrupt("bad chunk locator")
        return bytes(view[lo:hi])

    def _blocks(self, locs):
        """Sorted locators in one pack. Join adjacent cold spans without reading gaps."""
        cache = self.repo.cache
        pack = locs[0][2]
        total = locs[0][4]
        if any(loc[4] != total for loc in locs):
            raise Corrupt("inconsistent pack length")
        data = cache.peek(pack)
        if data is not None:
            if len(data) != total:
                raise Corrupt("bad pack length")
            for sha, n, _, off, _, _ in locs:
                yield self._slice(data, off, n, sha, 0, n)
            return
        i = 0
        while i < len(locs):
            h, n, _, start, _, _ = locs[i]
            hit = cache.peek(h)
            if hit is not None:
                if len(hit) != n:
                    raise Corrupt("bad chunk length")
                yield hit
                i += 1
                continue
            end = start + n
            j = i + 1
            while j < len(locs):
                other, size, _, pos, _, _ = locs[j]
                # A cached frame inside an uncached parent doesn't split its range.
                if pos > end or (pos + size > end and cache.peek(other) is not None):
                    break
                end = max(end, pos + size)
                j += 1
            if j == i + 1:
                yield self._piece((locs[i], 0, n))
            else:
                raw = self.repo.io.get(key("packs", pack), start, end - start)
                if len(raw) != end - start:
                    raise Corrupt("short pack range")
                for sha, size, _, pos, _, _ in locs[i:j]:
                    block = self._slice(raw, pos - start, size, sha, 0, size)
                    yield cache.get(sha, lambda block=block: block)
            i = j

    def _run(self, pieces):
        if len(pieces) == 1:
            return self._piece(pieces[0])
        blocks = self._blocks([loc for loc, _, _ in pieces])
        return b"".join(block[lo:hi] for block, (_, lo, hi) in zip(blocks, pieces, strict=True))

    def stream(self, path, offset=0, length=None):
        if offset < 0 or (length is not None and length < 0):
            raise ValueError("negative offset or length")
        entry = self.entry(path)
        if entry["kind"] != "file":
            raise ValueError(f"expected a regular file: {path}")
        end = entry["size"] if length is None else min(offset + length, entry["size"])
        if offset >= end:
            return
        runs = []
        begin = 0
        for loc in entry["chunks"]:
            n = loc[1]
            if begin + n > offset:
                # A sequential read of a patched chunk need not issue a GET
                # per frame. Keep framed locators on the sparse path above.
                prev = runs[-1][-1][0] if runs else None
                if (
                    prev is None or loc[5] or prev[5] or prev[2] != loc[2]
                    or prev[3] + prev[1] != loc[3]
                ):
                    runs.append([])
                runs[-1].append((loc, max(0, offset - begin), min(n, end - begin)))
            begin += n
            if begin >= end:
                break
        if len(runs) == 1:
            yield self._run(runs[0])
        else:
            yield from parallel(self.repo.workers, self._run, runs)

    def read(self, path, offset=0, length=None):
        return b"".join(self.stream(path, offset, length))

    def select(self, only):
        if not only:
            return self.entries
        selected = {""}
        for prefix in only:
            check_path(prefix)
            if prefix not in self.entries:
                raise FileNotFoundError(prefix)
            if not prefix:
                return self.entries
            selected.update(p for p in self.entries if p.startswith(prefix + "/"))
            while prefix:
                selected.add(prefix)
                prefix = prefix.rpartition("/")[0]
        return {p: self.entries[p] for p in sorted(selected)}

    def prefetch(self, only=None):
        packs = {c[2] for e in self.select(only).values() for c in e.get("chunks", ())}

        def load(h):
            return len(self.repo.blob("packs", h))

        return sum(parallel(self.repo.workers, load, sorted(packs)))

    def checkout(self, destination, only=None):
        """Materialize into a new private directory. Write each pack in one pass."""
        selected = self.select(only)
        root = Path(destination)
        root.mkdir(mode=0o700)
        groups = {}
        try:
            for path, entry in selected.items():
                target = root / path
                if entry["kind"] == "dir" and path:
                    target.mkdir(mode=0o700)
                elif entry["kind"] == "file":
                    target.touch(mode=0o600, exist_ok=False)
                    pos = 0
                    for loc in entry["chunks"]:
                        groups.setdefault(loc[2], []).append((target, pos, loc))
                        pos += loc[1]

            def restore(item):
                pack, tasks = item
                # As in the native reader, use physical coverage, counting
                # duplicates and overlapping parent/frame spans only once.
                total = tasks[0][2][4]
                covered = last = 0
                if only:
                    tasks.sort(key=lambda t: t[2][3])
                    for _, _, (_, n, _, off, size, _) in tasks:
                        if size != total:
                            raise Corrupt("bad pack length")
                        covered += max(0, off + n - max(last, off))
                        last = max(last, off + n)
                if only and covered * 2 < total:
                    blocks = self._blocks([loc for _, _, loc in tasks])
                    data = None
                else:
                    data = self.repo.blob("packs", pack)
                for target, pos, loc in tasks:
                    h, n, _, off, size, _ = loc
                    if data is None:
                        block = next(blocks)
                    else:
                        if len(data) != size:
                            raise Corrupt("bad pack length")
                        block = self._slice(data, off, n, h, 0, n)
                    with target.open("r+b") as stream:
                        stream.seek(pos)
                        stream.write(block)

            for _ in parallel(self.repo.workers, restore, groups.items()):
                pass
            # Links are installed last and can never be an ancestor of a file.
            for path, e in selected.items():
                if e["kind"] == "link":
                    (root / path).symlink_to(e["target"])
            for path in sorted(selected, reverse=True):
                target, e = root / path, selected[path]
                if e["kind"] != "link":
                    target.chmod(e["mode"])
                os.utime(target, ns=(e["mtime"], e["mtime"]), follow_symlinks=False)
        except BaseException:
            shutil.rmtree(root, ignore_errors=True)
            raise

    def verify(self):
        """Bypass caches, even when verifying a view that has already been read."""
        view = Snapshot(self.repo, self.id, json.loads(self.repo.origin("commits", self.id)))
        rows = {}
        for page in parallel(
            self.repo.workers, lambda i: view._page(i, verify=True), range(len(view.ids))
        ):
            rows.update(page)
        check_tree(rows)
        groups = {}
        for e in rows.values():
            for loc in e.get("chunks", ()):
                locs = groups.setdefault(loc[2], {})
                if locs.setdefault((loc[0], loc[3]), loc) != loc:
                    raise Corrupt("inconsistent duplicate locator")

        def inspect(item):
            h, locs = item
            data = self.repo.origin("packs", h)
            for sha, n, _, start, size, frames in locs.values():
                chunk = self._slice(data, start, n, sha, 0, n)
                if len(data) != size or any(
                    digest(chunk[j * FRAME : (j + 1) * FRAME]) != expected
                    for j, expected in enumerate(frames)
                ):
                    raise Corrupt(f"invalid frame or pack length: {h}")
            return len(data)

        return sum(parallel(self.repo.workers, inspect, groups.items()))
