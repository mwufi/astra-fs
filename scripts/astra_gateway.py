#!/usr/bin/env python3
"""Run one private Astra gateway. Terminate TLS at a trusted local proxy."""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import signal
import sys
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from bridges.cloud.http import Gateway
from bridges.cloud.origin import Origin
from bridges.cloud.staging import Staging
from scripts.astra_auth import validate


def options(argv):
    parser = argparse.ArgumentParser(description=__doc__)
    engine = parser.add_mutually_exclusive_group(required=True)
    engine.add_argument("--bin", type=Path, help="trusted native drift executable")
    engine.add_argument("--reference", action="store_true", help="development only, Python codec")
    parser.add_argument("--batch-small", action="store_true", help="enable pinned small-file batches")
    parser.add_argument("--store", required=True)
    parser.add_argument("--auth-file", type=Path, required=True)
    parser.add_argument("--state", type=Path, required=True)
    parser.add_argument("--init", action="store_true", help="create main if absent")
    parser.add_argument("--listen", default="127.0.0.1", choices=["127.0.0.1"])
    parser.add_argument("--port", type=int, default=8787)
    parser.add_argument("--max-upload-bytes", type=int, default=32 << 30)
    parser.add_argument("--max-staged-bytes", type=int, default=64 << 30)
    parser.add_argument(
        "--trace", action="store_true", help="record read sizes and native counters"
    )
    args = parser.parse_args(argv)
    if args.batch_small and not args.bin:
        parser.error("--batch-small requires --bin")
    if not 0 < args.max_upload_bytes <= args.max_staged_bytes < 1 << 63:
        parser.error("expected positive file limit <= staging budget")
    if not 0 <= args.port <= 65535:
        parser.error("invalid port")
    return args


@contextlib.contextmanager
def serve(args):
    validate(args.auth_file)
    state = args.state.resolve()
    auth = args.auth_file.resolve()
    if auth.is_relative_to(state):
        raise ValueError("keep auth file outside staging")
    store = args.store
    if "://" in store and not store.startswith("s3://"):
        raise ValueError("use an absolute directory path or s3://bucket/prefix")
    if "://" not in store:
        path = Path(store).expanduser().resolve()
        if path.is_relative_to(state) or state.is_relative_to(path) or auth.is_relative_to(path):
            raise ValueError("store, staging and authentication must be separate")
        namespace = store = str(path)
    if args.bin:
        os.environ["DRIFT_S3_BRIDGE"] = str(ROOT / "store/s3_bridge.py")
    with contextlib.ExitStack() as stack:
        origin = stack.enter_context(contextlib.closing(
            Origin(store, args.bin, stats=args.trace, batch_small=args.batch_small)
        ))
        if store.startswith("s3://"):
            s3 = origin.repo.io.store
            namespace = json.dumps([s3.client.meta.endpoint_url, s3.bucket, s3.prefix])
        stages = stack.enter_context(
            contextlib.closing(
                Staging(
                    args.state,
                    origin,
                    namespace,
                    max_file=args.max_upload_bytes,
                    max_total=args.max_staged_bytes,
                )
            )
        )
        if args.init:
            origin.initialize()
        server = stack.enter_context(
            Gateway((args.listen, args.port), origin, stages, args.auth_file, trace=args.trace)
        )
        yield server


def main(argv=None):
    os.umask(0o077)
    args = options(argv)
    with serve(args) as server:

        def stop(*_):
            threading.Thread(target=server.shutdown, daemon=True).start()

        for sig in (signal.SIGINT, signal.SIGTERM):
            signal.signal(sig, stop)
        print(
            json.dumps(
                {
                    "listen": server.server_address[0],
                    "port": server.server_port,
                    "engine": "blood" if args.bin else "reference",
                }
            ),
            flush=True,
        )
        server.serve_forever(poll_interval=0.25)


if __name__ == "__main__":
    main()
