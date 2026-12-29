"""One S3 client per Blood CLI process. Blood owns the on-disk format.

DRIFT_S3_BRIDGE should be the absolute path to this trusted script. Standard
AWS SDK credentials and region settings are inherited, never passed on argv.
"""

import contextlib
import os
import re
import struct
import sys
from pathlib import Path
from urllib.parse import urlsplit

if __package__:
    # In a gateway, catch the same exception classes as its existing SDK store.
    from reference.driftfs.store import Conflict, Missing, S3Store, http_status, open_store
else:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "reference"))
    from driftfs.store import Conflict, Missing, S3Store, http_status, open_store

MAX_OBJECT_BYTES = 134_217_728


def failure_status(exc):
    # This byte is the entire diagnostic channel. SDK messages, response
    # bodies, headers and even exception class names can contain private data.
    status = http_status(exc)
    if status == 429:
        return 5
    if status in (401, 403):
        return 6
    if status is not None and status >= 500:
        return 7
    if type(exc).__name__ == "ReadTimeoutError":
        return 8
    if isinstance(exc, (ConnectionError, TimeoutError)) or type(exc).__name__ in (
        "ConnectionClosedError",
        "ConnectTimeoutError",
        "EndpointConnectionError",
        "HTTPClientError",
    ):
        return 9
    return 1


def valid_branch(name):
    return re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", name) and not re.fullmatch(
        r"[a-f0-9]{64}", name
    )


def execute(store, op, key, a, b, data):
    if op not in ("range", "cas") and (a or b):
        raise ValueError("unexpected request fields")
    if op == "put":
        if key == "refs" or key.startswith("refs/"):
            raise ValueError("refs require CAS")
        store.put(key, data)
    elif op == "get":
        return store.get(key)
    elif op == "range":
        if not a.isdecimal() or not b.isdecimal() or int(b) > MAX_OBJECT_BYTES:
            raise ValueError("invalid range")
        return store.get(key, int(a), int(b))
    elif op == "list" and key == "refs":
        prefix = (store.prefix + "/" if store.prefix else "") + "refs/"
        pages = store.client.get_paginator("list_objects_v2")
        names = []
        for page in pages.paginate(Bucket=store.bucket, Prefix=prefix, Delimiter="/"):
            for item in page.get("Contents", []):
                name = item["Key"].removeprefix(prefix)
                if valid_branch(name):
                    names.append(name)
                    if len(names) > 100_000:
                        raise ValueError("too many branches to list")
        return "\n".join(names).encode("ascii")
    elif op == "inventory" and key in {"commits", "pages", "packs"}:
        prefix = (store.prefix + "/" if store.prefix else "") + key + "/"
        pages = store.client.get_paginator("list_objects_v2")
        ids = []
        for page in pages.paginate(Bucket=store.bucket, Prefix=prefix):
            for item in page.get("Contents", []):
                suffix = item["Key"].removeprefix(prefix)
                if re.fullmatch(r"[0-9a-f]{2}/[0-9a-f]{64}", suffix) and suffix[:2] == suffix[3:5]:
                    ids.append(suffix[3:])
                    if len(ids) > 100_000:
                        raise ValueError("too many objects for a single inventory")
        return "\n".join(ids).encode("ascii")
    elif op == "cas":
        if (
            not key.startswith("refs/")
            or not valid_branch(key[5:])
            or (a and not re.fullmatch(r"[a-f0-9]{64}", a))
            or not re.fullmatch(r"[a-f0-9]{64}", b)
        ):
            raise ValueError("invalid ref request")
        # Read bytes and ETag together. A racing PUT between this GET
        # and publication is rejected by the S3 conditional request. Only
        # S3Store may retry a rejected PUT, keeping that exact ETag.
        tag = None
        if a:
            try:
                previous, tag = store.read_ref(key)
            except Missing as exc:
                raise Conflict(key) from exc
            if not tag or not re.fullmatch(rb"[a-f0-9]{64}", previous):
                raise ValueError("invalid existing ref")
            if previous != a.encode("ascii"):
                raise Conflict(key)
        store.cas(key, tag, b.encode("ascii"))
    else:
        raise ValueError("unsupported operation")
    return b""


def connect(uri):
    if not uri.startswith("s3://"):
        raise ValueError("expected s3://bucket/prefix")
    store = open_store(uri)
    if isinstance(store, S3Store):
        endpoint = urlsplit(store.client.meta.endpoint_url)
        loopback = endpoint.scheme == "http" and endpoint.hostname in ("127.0.0.1", "::1")
        if (
            not endpoint.hostname
            or endpoint.username is not None
            or endpoint.query
            or endpoint.fragment
            or (endpoint.scheme != "https" and not loopback)
        ):
            raise ValueError("unsafe S3 endpoint")
    return store


def serve(uri, reader, writer):
    serve_existing(None, reader, writer, uri=uri)


def serve_existing(store, reader, writer, *, uri=None, allowed=None):
    """Keep an injected store fixed for the full lifetime of this connection."""
    # One line of ASCII fields followed by a length-delimited binary payload.
    while line := reader.readline(1024):
        if not line.endswith(b"\n"):
            raise ValueError("invalid request header")
        op, key, a, b, length = line[:-1].decode("ascii").split("\t")
        if allowed is not None and not allowed(op, key):
            raise ValueError("request outside workspace")
        n = int(length) if length.isdecimal() else -1
        if not 0 <= n <= MAX_OBJECT_BYTES or (op != "put" and n):
            raise ValueError("invalid request length")
        data = reader.read(n)
        if len(data) != n:
            raise EOFError("short request")
        if store is None:
            try:
                store = connect(uri)
            except Exception:  # noqa: BLE001
                writer.write(struct.pack("<BI", 10, 0))
                writer.flush()
                return
        try:
            reply = execute(store, op, key, a, b, data)
            if len(reply) > MAX_OBJECT_BYTES:
                raise ValueError("S3 response too large")
            status = 0
        except Conflict:
            status, reply = 3, b""
        except Missing:
            status, reply = 4, b""
        except Exception as exc:  # noqa: BLE001
            status, reply = failure_status(exc), b""
        # Release a completed upload before blocking for the next frame.
        del data
        writer.write(struct.pack("<BI", status, len(reply)))
        writer.write(reply)
        writer.flush()


if __name__ == "__main__":
    output = sys.stdout.buffer
    try:
        # Even SDK setup warnings can contain signed URLs or credentials.
        with (
            open(os.devnull, "w") as sink,
            contextlib.redirect_stdout(sink),
            contextlib.redirect_stderr(sink),
        ):
            serve(sys.argv[1], sys.stdin.buffer, output)
    except Exception:  # noqa: BLE001
        sys.exit(1)
