"""One S3 client per Blood CLI process. Blood owns the on-disk format.

DRIFT_S3_BRIDGE should be the absolute path to this trusted script. Standard
AWS SDK credentials and region settings are inherited, never passed on argv.
"""

import re
import struct
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "reference"))
from driftfs.store import Conflict, Missing, open_store  # noqa: E402

MAX_OBJECT_BYTES = 134_217_728


def execute(store, op, key, a, b, data):
    if op == "put":
        store.put(key, data)
    elif op == "get":
        return store.get(key)
    elif op == "range":
        return store.get(key, int(a), int(b))
    elif op == "list" and key == "refs":
        prefix = (store.prefix + "/" if store.prefix else "") + "refs/"
        pages = store.client.get_paginator("list_objects_v2")
        names = []
        for page in pages.paginate(Bucket=store.bucket, Prefix=prefix, Delimiter="/"):
            for item in page.get("Contents", []):
                name = item["Key"].removeprefix(prefix)
                if (re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", name)
                        and not re.fullmatch(r"[0-9a-f]{64}", name)):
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
        # Read bytes and ETag together. A racing PUT between this GET
        # and publication is rejected by the S3 conditional request.
        tag = None
        if a:
            try:
                previous, tag = store.read_ref(key)
            except Missing as exc:
                raise Conflict(key) from exc
            if previous != a.encode("ascii"):
                raise Conflict(key)
        store.cas(key, tag, b.encode("ascii"))
    else:
        raise ValueError("unsupported operation")
    return b""


def serve(uri, reader, writer):
    if not uri.startswith("s3://"):
        raise ValueError("expected s3://bucket/prefix")
    store = open_store(uri)
    # One line of ASCII fields followed by a length-delimited binary payload.
    while line := reader.readline(1024):
        if not line.endswith(b"\n"):
            raise ValueError("invalid request header")
        op, key, a, b, length = line[:-1].decode("ascii").split("\t")
        n = int(length)
        if not 0 <= n <= MAX_OBJECT_BYTES or (op != "put" and n):
            raise ValueError("invalid request length")
        data = reader.read(n)
        if len(data) != n:
            raise EOFError("short request")
        try:
            reply = execute(store, op, key, a, b, data)
            if len(reply) > MAX_OBJECT_BYTES:
                raise ValueError("S3 response too large")
            status = 0
        except Conflict:
            status, reply = 3, b""
        except Missing:
            status, reply = 4, b""
        except Exception as exc:
            print(f"{type(exc).__name__}: {exc}", file=sys.stderr)
            status, reply = 1, b""
        writer.write(struct.pack("<BI", status, len(reply)))
        writer.write(reply)
        writer.flush()


if __name__ == "__main__":
    try:
        serve(sys.argv[1], sys.stdin.buffer, sys.stdout.buffer)
    except Exception as exc:
        print(f"{type(exc).__name__}: {exc}", file=sys.stderr)
        sys.exit(1)
