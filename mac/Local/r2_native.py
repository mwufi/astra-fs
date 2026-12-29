"""Serve the desktop helper's one configured S3Store to its native Blood children."""

from __future__ import annotations

import contextlib
import os
import re
import socket
import socketserver
import tempfile
import threading

from reference.driftfs.store import S3Store
from store import s3_bridge

_ACTIVE = threading.Lock()
_OBJECT = re.compile(r"(?:commits|pages|packs)/([a-f0-9]{2})/\1[a-f0-9]{62}")


def _allowed(op, key):
    if op == "list":
        return key == "refs"
    if op == "inventory":
        return key in ("commits", "pages", "packs")
    if key.startswith("refs/"):
        return op in ("get", "cas") and s3_bridge.valid_branch(key[5:])
    return op in ("get", "range", "put") and _OBJECT.fullmatch(key)


class _Connection(socketserver.StreamRequestHandler):
    def handle(self):
        # The URI is an assertion about this connection. It never selects a
        # store, endpoint or prefix and is never included in diagnostics.
        self.connection.settimeout(5)
        if self.rfile.readline(1024) != self.server.expected:
            return
        self.connection.settimeout(None)
        # Darwin's default 8 KiB queue fragments each 128 KiB pack frame.
        # Leave larger system defaults alone and tolerate lower kernel caps.
        with contextlib.suppress(OSError):
            if self.connection.getsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF) < 128 << 10:
                self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 256 << 10)
        self.wfile.write(b"+")
        s3_bridge.serve_existing(self.server.store, self.rfile, self.wfile, allowed=_allowed)


class _Server(socketserver.ThreadingUnixStreamServer):
    # Many pinned readers can start together before the first accept runs.
    request_queue_size = 64

    def __init__(self, path, store):
        self.store = store
        self.expected = f"s3://{store.bucket}/{store.prefix}\n".encode("ascii")
        self.connections = set()
        self.lock = threading.Lock()
        self.stopping = False
        super().__init__(path, _Connection)

    def process_request_thread(self, request, address):
        with self.lock:
            if self.stopping:
                self.shutdown_request(request)
                return
            self.connections.add(request)
        try:
            super().process_request_thread(request, address)
        finally:
            with self.lock:
                self.connections.remove(request)

    def handle_error(self, request, address):
        # A broken client or a malformed frame closes this connection. Never
        # let socketserver print a traceback containing SDK or workspace data.
        pass

    def stop(self):
        self.shutdown()
        with self.lock:
            self.stopping = True
            for connection in self.connections:
                with contextlib.suppress(OSError):
                    connection.shutdown(socket.SHUT_RDWR)


@contextlib.contextmanager
def transport(store, *, pack_puts=1):
    """Expose one native socket after SDK setup in the single-workspace helper.

    The context owns the process environment until the gateway stops. Its SDK
    clients are already configured. Only an explicit pack_puts argument
    enables overlapping immutable uploads, bounded per native process.
    """
    if not isinstance(store, S3Store) or not store.prefix:
        raise ValueError("expected a configured S3 workspace with a private prefix")
    if type(pack_puts) is not int or not 1 <= pack_puts <= 4:
        raise ValueError("expected 1 to 4 concurrent R2 pack PUTs")
    if not _ACTIVE.acquire(blocking=False):
        raise RuntimeError("a native R2 workspace is already active")
    try:
        # Darwin's sockaddr_un has room for only 104 path bytes.
        parent = tempfile.gettempdir()
        if os.pathsep in parent or len(os.fsencode(parent)) > 76:
            parent = "/tmp"
        with tempfile.TemporaryDirectory(prefix="astra-", dir=parent) as directory:
            path = os.path.join(directory, "r2.sock")
            with _Server(path, store) as server:
                os.chmod(path, 0o600)
                thread = threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True)
                thread.start()
                previous = os.environ.copy()
                try:
                    os.environ.clear()
                    # Native commands use absolute executable paths. Keep
                    # PATH empty of programs and pass no SDK or worker config.
                    os.environ.update(PATH=directory, ASTRA_R2_SOCKET=path)
                    if pack_puts > 1:
                        os.environ["ASTRA_R2_PACK_PUTS"] = str(pack_puts)
                    yield path
                finally:
                    os.environ.clear()
                    os.environ.update(previous)
                    server.stop()
                    thread.join()
    finally:
        _ACTIVE.release()
