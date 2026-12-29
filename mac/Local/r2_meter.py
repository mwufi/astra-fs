"""Count successful R2 downloads at the SDK boundary, outside the verified cache."""

from __future__ import annotations

import json
import os
import select
import stat
import threading
import time
from collections import Counter


class MeteredBody:
    """The StreamingBody interface consumed by S3Store. Never prefetch bytes to count them."""

    def __init__(self, body, meter, field):
        self.body = body
        self.meter = meter
        self.field = field

    def read(self, amt=None):
        data = self.body.read(amt)
        self.meter.received(self.field, len(data))
        return data

    def readinto(self, buffer):
        count = self.body.readinto(buffer)
        self.meter.received(self.field, count)
        return count

    def close(self):
        self.body.close()


class R2Meter:
    def __init__(self, prefix):
        self.pack_prefix = prefix + "/packs/"
        self.lock = threading.Lock()
        self.counts = Counter(
            pack_bytes=0,
            metadata_bytes=0,
            pack_requests=0,
            metadata_requests=0,
            range_requests=0,
            list_requests=0,
        )

    def install(self, session):
        session.register("before-parameter-build.s3.GetObject", self.classify)
        session.register("after-call.s3.GetObject", self.opened)
        session.register("after-call.s3.ListObjectsV2", self.listed)

    def classify(self, params, context, **_):
        # Carry a boolean in botocore's per-call context. The counters never
        # retain object keys, client IDs, credentials or URLs.
        context["astra_pack"] = params["Key"].startswith(self.pack_prefix)

    def opened(self, http_response, parsed, context, **_):
        if http_response.status_code not in (200, 206):
            return
        kind = "pack" if context["astra_pack"] else "metadata"
        with self.lock:
            self.counts[kind + "_requests"] += 1
            self.counts["range_requests"] += int(http_response.status_code == 206)
        parsed["Body"] = MeteredBody(parsed["Body"], self, kind + "_bytes")

    def listed(self, http_response, **_):
        if http_response.status_code == 200:
            # List responses have already been read in full by the XML parser.
            size = len(http_response.content)
            with self.lock:
                self.counts.update(metadata_requests=1, list_requests=1, metadata_bytes=size)

    def received(self, field, amount):
        if amount:
            with self.lock:
                self.counts[field] += amount

    def frame_hit(self):
        with self.lock:
            self.counts["cache_hits"] += 1

    def reporter(self, fd, cache):
        """Send only changed, cumulative counts on the desktop's private pipe."""
        if not stat.S_ISFIFO(os.fstat(fd).st_mode):
            raise ValueError("Expected a private status pipe")
        os.set_blocking(fd, False)
        previous = None
        deadline = 0

        def report():
            nonlocal previous, deadline
            now = time.monotonic()
            if now < deadline:
                return
            deadline = now + 2
            counts = self.snapshot(cache.hits)
            if counts == previous:
                return
            line = (json.dumps(counts) + "\n").encode()
            # Atomic, best effort. A stalled desktop must never block the gateway.
            if len(line) > select.PIPE_BUF:
                return
            try:
                os.write(fd, line)
                previous = counts
            except BlockingIOError:
                pass  # Retry the latest totals on the next tick.
            except OSError:
                deadline = float("inf")

        return report

    def snapshot(self, metadata_hits=None):
        with self.lock:
            result = dict(self.counts)
        if metadata_hits is not None:
            result["cache_hits"] = result.get("cache_hits", 0) + metadata_hits
        result["received_bytes"] = result["pack_bytes"] + result["metadata_bytes"]
        result["get_requests"] = result["pack_requests"] + result["metadata_requests"]
        return result
