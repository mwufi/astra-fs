"""Private HTTP adapter. Expose only through a trusted TLS proxy or SSH tunnel."""

from __future__ import annotations

import errno
import hashlib
import json
import re
import sqlite3
import sys
import threading
import time
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qsl, urlsplit

from bridges.cloud.origin import (
    PATCH_MAX,
    Error,
    NamespaceEdit,
    Patch,
    PatchReceipt,
    Upload,
    branch_name,
    file_path,
)
from bridges.cloud.staging import BLOCK
from reference.driftfs.layout import encode
from reference.driftfs.store import Conflict, Missing
from scripts.astra_auth import authenticate

TYPES = {
    "mp4": "video/mp4",
    "mov": "video/quicktime",
    "m4v": "video/x-m4v",
    "m4a": "audio/mp4",
    "mp3": "audio/mpeg",
    "webm": "video/webm",
    "png": "image/png",
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
}
META_LIMIT = 32 << 20
JSON_LIMIT = 64 << 10


def number(text):
    if not re.fullmatch(r"[0-9]{1,19}", text):
        raise Error(400, "invalid integer")
    return int(text)


def byte_range(value, size):
    if value is None:
        return 0, size
    match = re.fullmatch(r"(?i:bytes)=([0-9]{0,19})-([0-9]{0,19})", value)
    if match and any(match.groups()):
        left, right = match.groups()
        first = int(left) if left else max(0, size - int(right))
        end = min(size, int(right) + 1) if left and right else size
        if first < end:
            return first, end
    raise Error(
        416,
        "expected one satisfiable byte range",
        **{"Content-Range": f"bytes */{size}", "Accept-Ranges": "bytes"},
    )


def unique(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise Error(400, "duplicate field")
    return fields


class Gateway(ThreadingHTTPServer):
    daemon_threads = False
    request_queue_size = 32
    allow_reuse_address = True

    def __init__(self, address, origin, staging, auth_file, *, clients=24, trace=False):
        self.origin, self.staging, self.auth_file = origin, staging, auth_file
        self.slots = threading.BoundedSemaphore(clients)
        self.patch_slots = threading.BoundedSemaphore(2)
        self.meter_lock = threading.Lock()
        self.meter = Counter(file_bytes=0, ranges=0, whole_files=0, upload_bytes=0)
        if origin.batch_small:
            self.meter.update(small_batches=0, small_files=0)
        self.storage_meter = None
        self.trace = trace
        self.next_gc = time.monotonic() + 60
        super().__init__(address, Handler)

    def process_request(self, request, client_address):
        if not self.slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()

    def service_actions(self):
        if time.monotonic() >= self.next_gc:
            self.next_gc = time.monotonic() + 60
            try:
                self.staging.collect()
            except (OSError, sqlite3.Error) as exc:
                print("staging cleanup failed", type(exc).__name__, file=sys.stderr)

    def handle_error(self, request, client_address):
        # No raw request lines, filenames, query strings, identities or secrets.
        print("gateway connection error", type(sys.exc_info()[1]).__name__, file=sys.stderr)


class Handler(BaseHTTPRequestHandler):
    server: Gateway
    protocol_version = "HTTP/1.1"
    # Headers and body are separate writes. Don't hold small replies waiting
    # for a delayed ACK of the headers on persistent connections.
    disable_nagle_algorithm = True
    server_version = "Astra"
    sys_version = ""
    timeout = 15

    def log_message(self, *args):
        pass

    def send_error(self, code, message=None, explain=None):
        self.close_connection = True
        self._json({"error": "invalid HTTP request"}, code)

    def handle_expect_100(self):
        self.send_error(417)
        return False

    def one(self, name, default=None):
        values = self.headers.get_all(name, [])
        if len(values) > 1:
            raise Error(400, "duplicate request header")
        return values[0] if values else default

    def _reply(self, code, content_type, data, headers=None, length=None):
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        if code != 304:
            self.send_header("Content-Length", str(len(data) if length is None else length))
        self.send_header("Cache-Control", "private, no-store, no-transform")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'none'")
        if self.close_connection:
            self.send_header("Connection", "close")
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        if data and self.command != "HEAD":
            self.wfile.write(data)

    def _json(self, value, status=200, headers=None):
        body = encode(value)
        if len(body) > META_LIMIT:
            raise Error(413, "metadata response exceeds limit")
        self._reply(status, "application/json", body, headers)

    def _read(self, limit):
        if self.length > limit:
            raise Error(413, "body exceeds limit")
        data = self.rfile.read(self.length)
        if len(data) != self.length:
            raise Error(400, "short request body")
        return data

    def _body(self, limit=JSON_LIMIT):
        if self.one("Content-Type", "").split(";")[0].lower() != "application/json":
            raise Error(415, "send application/json")
        raw = self._read(limit)
        # Large patches contain base64, a bounded number of objects and at
        # most 8 KiB of path and message. Avoid expanding huge arrays in RAM.
        if limit == BLOCK and sum(raw.count(token) for token in (b"[", b"{", b",")) > 16384:
            raise Error(400, "too many JSON elements")
        try:
            obj = json.loads(raw.decode("utf8"), object_pairs_hook=unique)
        except (ValueError, RecursionError):
            raise Error(400, "invalid JSON") from None
        if not isinstance(obj, dict):
            raise Error(400, "expected a JSON object")
        return obj

    def _patch(self, actor):
        receipt = PatchReceipt() if self.one("X-Astra-Patch-Receipt") == "1" else None
        if not self.server.patch_slots.acquire(blocking=False):
            raise Error(503, "patch requests busy", **{"Retry-After": "2"})
        try:
            spec = Patch.parse(self._body(BLOCK))
            commit, pack_cost = self.server.origin.patch(
                spec, actor, self.server.staging.max_file, receipt=receipt
            )
            # The write succeeded even if reading its optional receipt fails.
            count = sum(len(data) for _, data in spec.parts)
            with self.server.meter_lock:
                self.server.meter.update(
                    patches=1,
                    patch_bytes=count,
                    upload_bytes=count,
                    **pack_cost,
                )
            reply = {"commit": commit}
            if receipt is not None:
                reply["receipt"] = self.server.origin.patch_receipt(spec, commit, receipt.native)
        finally:
            self.server.patch_slots.release()
        self._json(reply)

    def _small(self):
        fields = self._body(256 << 10)
        report_layout = self.one("X-Astra-Report-Layout") == "1"
        data = self.server.origin.read_small(fields, report_layout=report_layout)
        headers = {
            "X-Astra-Commit": fields["commit"],
            "X-Astra-SHA256": hashlib.sha256(data).hexdigest(),
        }
        with self.server.meter_lock:
            self.server.meter.update(
                small_batches=1, small_files=len(fields["paths"]), file_bytes=len(data)
            )
        self._reply(200, "application/octet-stream", data, headers)

    def _file(self, ref, path):
        file_path(path)
        with self.server.origin.view(ref) as view:
            entry = view.entries.get(path)
            if not entry or entry["kind"] != "file":
                raise Error(404, "file unavailable")
            size = entry["size"]
            tag = '"' + hashlib.sha256(view.id.encode() + b"\x00" + path.encode()).hexdigest() + '"'
            headers = {"Accept-Ranges": "bytes", "ETag": tag, "X-Astra-Commit": view.id}
            mime = TYPES.get(path.rsplit(".", 1)[-1].lower(), "application/octet-stream")
            if self.one("If-Match") not in (None, tag, "*"):
                raise Error(412, "file has changed", **headers)
            if self.one("If-None-Match") in (tag, "*"):
                return self._reply(304, mime, b"", headers)
            if self.command == "HEAD":
                return self._reply(200, mime, b"", headers, size)
            requested = self.one("Range")
            if self.one("If-Range") not in (None, tag):
                requested = None
            start, end = byte_range(requested, size)
            if end - start > BLOCK:
                raise Error(
                    413,
                    "request a range of at most 8 MiB",
                    **{"Accept-Ranges": "bytes", "X-Astra-Max-Read": str(BLOCK)},
                )
            if requested:
                headers["Content-Range"] = f"bytes {start}-{end - 1}/{size}"
            data = view.read(path, start, end - start)
            if len(data) != end - start:
                raise OSError("unexpected short read")
            headers["X-Astra-SHA256"] = hashlib.sha256(data).hexdigest()
        # Count the complete verified buffer handed to the transport, even if
        # a seek cancels its socket. This is an upper bound on received media.
        with self.server.meter_lock:
            self.server.meter["file_bytes"] += len(data)
            self.server.meter["ranges" if requested else "whole_files"] += 1
        if self.server.trace:
            print(
                json.dumps({"event": "read", "offset": start, "length": len(data), "size": size}),
                file=sys.stderr,
                flush=True,
            )
        self._reply(206 if requested else 200, mime, data, headers)

    def _route(self):
        if self.one("Transfer-Encoding") is not None or self.one("Content-Encoding") is not None:
            raise Error(400, "encoded request bodies are disabled")
        if self.one("Host") is None:
            raise Error(400, "missing host")
        self.length = number(self.one("Content-Length", "0"))
        if self.command not in {"PUT", "POST"} and self.length:
            raise Error(400, "unexpected body")
        if len(self.path) > 20_480:
            raise Error(414, "request target too large")
        url = urlsplit(self.path)
        if url.scheme or url.netloc or url.fragment or not url.path.startswith("/"):
            raise Error(400, "invalid request target")
        route = url.path
        if route == "/healthz" and self.command in {"GET", "HEAD"} and not url.query:
            return self._json({"ok": True})
        actor = authenticate(self.server.auth_file, self.one("Authorization", ""))
        if not actor:
            raise Error(401, "authentication required", **{"WWW-Authenticate": "Bearer"})
        try:
            params = unique(
                parse_qsl(
                    url.query,
                    keep_blank_values=True,
                    strict_parsing=True,
                    errors="strict",
                    max_num_fields=4,
                )
            )
        except ValueError:
            raise Error(400, "invalid query") from None
        origin, stages = self.server.origin, self.server.staging
        method = self.command
        if method in {"GET", "HEAD"}:
            if route == "/v1/access" and not params:
                return self._json(
                    {
                        "branch": actor.branch,
                        "subtree": actor.subtree,
                        "fork": actor.allow_fork,
                        "expires": actor.expires_at,
                        "max_upload": stages.max_file,
                        "patch_max": PATCH_MAX,
                        "patch_metadata": True,
                        "small_ranges": True,
                        **({"batch_small": True} if origin.batch_small else {}),
                        "head_parents": True,
                        "upload_metadata": True,
                    }
                )
            if route == "/v1/branches" and not params:
                return self._json({"branches": origin.branches()})
            if route == "/v1/meter" and not params:
                with self.server.meter_lock:
                    snapshot = dict(self.server.meter)
                if self.server.storage_meter is not None:
                    snapshot.update(self.server.storage_meter())
                return self._json(snapshot)
            ref = params.pop("ref", "main")
            if route == "/v1/head" and params == {"parents": "1"}:
                return self._json(origin.head_info(ref))
            if route == "/v1/head" and not params:
                return self._json({"commit": origin.resolve(ref)})
            if route == "/v1/tree" and not params:
                return self._json(origin.tree(ref))
            if route == "/v1/log" and params.keys() <= {"limit"}:
                limit = number(params.get("limit", "20"))
                if not 1 <= limit <= 100:
                    raise Error(400, "limit must be 1..100")
                return self._json({"commits": origin.log(ref, limit)})
            if route == "/v1/file" and params.keys() == {"path"}:
                return self._file(ref, params["path"])
        if method == "POST" and not params:
            if route == "/v1/small" and origin.batch_small:
                return self._small()
            if route == "/v1/fork":
                fields = self._body()
                if fields.keys() != {"base", "branch"}:
                    raise Error(400, "expected base and branch")
                if not actor.can_fork(branch_name(fields["branch"])):
                    raise Error(403, "branch creation outside grant")
                return self._json({"commit": origin.fork(**fields)})
            if route == "/v1/apply":
                edit = NamespaceEdit.parse(self._body())
                return self._json({"commit": origin.apply(edit, actor)})
            if route == "/v1/patch":
                return self._patch(actor)
            if route == "/v1/uploads":
                return self._json(stages.begin(actor, Upload.parse(self._body())))
        match = re.fullmatch(r"/v1/uploads/([a-f0-9]{32})(/commit)?", route)
        if match:
            key = match[1]
            if match[2]:
                if method == "POST" and not params and not self._body():
                    return self._json(stages.commit(actor, key))
            elif method == "PUT" and params.keys() == {"offset"}:
                checksum = self.one("X-Astra-SHA256", "")
                block = self._read(BLOCK)
                result = stages.append(actor, key, number(params["offset"]), block, checksum)
                with self.server.meter_lock:
                    self.server.meter["upload_bytes"] += len(block)
                return self._json(result)
            elif method == "DELETE" and not params:
                return self._json(stages.cancel(actor, key))
        raise Error(404, "unknown operation or parameters")

    def _dispatch(self):
        try:
            return self._route()
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True
            return
        except Error as exc:
            error = exc
        except Missing:
            error = Error(404, "revision unavailable")
        except Conflict:
            error = Error(409, "branch changed or already exists")
        except UnicodeError:
            error = Error(400, "expected valid UTF-8")
        except Exception as exc:  # noqa: BLE001 - sanitize backend errors at the HTTP boundary
            print("storage error", type(exc).__name__, file=sys.stderr, flush=True)
            if isinstance(exc, OSError) and exc.errno in (errno.ENOSPC, errno.EDQUOT):
                error = Error(507, "insufficient staging space")
            else:
                error = Error(502, "storage operation failed")
        self.close_connection = True
        self._json({"error": str(error)}, error.status, error.headers)

    do_GET = do_HEAD = do_POST = do_PUT = do_DELETE = _dispatch
