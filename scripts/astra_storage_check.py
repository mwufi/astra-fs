#!/usr/bin/env python3
"""Opt-in S3 preflight. Writes synthetic objects in a new private scratch child."""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import secrets
import sys
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from reference.driftfs.layout import FRAME, key
from reference.driftfs.repo import Repo
from reference.driftfs.store import Conflict, Missing, S3Store

SCRATCH = re.compile(
    r"s3://([a-z0-9][a-z0-9.-]{1,61}[a-z0-9])/([a-zA-Z0-9_-]+(?:/[a-zA-Z0-9_-]+)*)"
)
REF = "refs/main"


def require(condition):
    if not condition:
        raise ValueError("storage check failed")


def fixture():
    """Generate valid v1 commits, including two alternative children of one base."""
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        files, objects = root / "files", root / "objects"
        files.mkdir()
        source = files / "sample.bin"
        source.write_bytes(secrets.token_bytes(FRAME + 257))
        repo = Repo(objects, workers=1)
        base = repo.push("main", files)
        pack = key("packs", base.entry("sample.bin")["chunks"][0][2])
        repo.fork(base.id, "other")
        proposals = []
        for branch in ("main", "other"):
            source.write_text(branch)
            proposals.append(repo.replace(branch, "sample.bin", source, base.id).id.encode())
        payloads = {
            p.relative_to(objects).as_posix(): p.read_bytes()
            for kind in ("packs", "pages", "commits")
            for p in (objects / kind).glob("*/*")
        }
        return payloads, pack, base.id.encode(), proposals


def client():
    # Import and resolve credentials only after explicit opt-in and URI validation.
    import boto3
    from botocore.config import Config

    return boto3.session.Session().client(
        "s3",
        endpoint_url=os.getenv("AWS_ENDPOINT_URL_S3"),
        config=Config(connect_timeout=5, read_timeout=15, retries={"total_max_attempts": 1}),
    )


def check(s3, bucket, prefix, result):
    endpoint = urlsplit(s3.meta.endpoint_url)
    require(
        endpoint.hostname
        and endpoint.username is None
        and not endpoint.query
        and not endpoint.fragment
    )
    require(
        endpoint.scheme == "https"
        or (endpoint.scheme == "http" and endpoint.hostname in ("127.0.0.1", "::1"))
    )
    result["step"] = "local_fixture"
    objects, pack, base, candidates = fixture()
    store = S3Store(bucket, prefix, client=s3)
    allowed = {prefix + "/" + name: len(value) for name, value in objects.items()}
    ref = prefix + "/" + REF
    allowed[ref] = len(base)

    def fence(params, model, **_):
        require(params.get("Bucket") == bucket)
        if model.name == "ListObjectsV2":
            require(params.get("Prefix") == prefix + "/")
            return
        require(params.get("Key") in allowed)
        if model.name == "PutObject":
            require(
                params.get("IfNoneMatch") == "*" or (params["Key"] == ref and params.get("IfMatch"))
            )
        else:
            require(model.name == "GetObject")

    def inventory():
        page = s3.list_objects_v2(Bucket=bucket, Prefix=prefix + "/", MaxKeys=len(allowed) + 1)
        require(
            page.get("Prefix") == prefix + "/"
            and page.get("IsTruncated") is False
            and not page.get("CommonPrefixes")
        )
        contents = page.get("Contents", ())
        items = {item["Key"]: item["Size"] for item in contents}
        require(len(contents) == len(items) == page.get("KeyCount"))
        require(items.keys() <= allowed.keys() and all(size >= 0 for size in items.values()))
        return items

    responses = threading.local()

    def observe_put(http_response, **_):
        responses.status = http_response.status_code

    def update(expected, value):
        responses.status = None
        try:
            tag = store.cas(REF, expected, value)
        except Conflict:
            tag = None
        return tag, responses.status

    s3.meta.events.register("before-parameter-build.s3", fence)
    s3.meta.events.register("after-call.s3.PutObject", observe_put)
    result["step"] = "empty_prefix"
    require(not inventory())
    result["step"] = "missing_key"
    try:
        store.read_ref(REF)
    except Missing as exc:
        result["missing_http"] = exc.__cause__.response["ResponseMetadata"]["HTTPStatusCode"]
        require(result["missing_http"] == 404)
    else:
        raise ValueError("unexpected existing ref")

    try:
        result["step"] = "immutable_puts"
        for name, data in objects.items():
            store.put(name, data)
        result["step"] = "create_ref"
        tag, result["create_http"] = update(None, base)
        require(tag and store.read_ref(REF) == (base, tag))
        result["step"] = "duplicate_create"
        _, result["duplicate_http"] = update(None, candidates[0])
        require(result["duplicate_http"] == 412 and store.read_ref(REF) == (base, tag))

        result["step"] = "byte_range"
        start, length = FRAME - 3, 8
        seen = []

        def observe(http_response, parsed, **_):
            result["range_http"] = http_response.status_code
            seen.append((http_response.status_code, parsed.get("ContentRange")))

        s3.meta.events.register("after-call.s3.GetObject", observe)
        sample = store.get(pack, start, length)
        s3.meta.events.unregister("after-call.s3.GetObject", observe)
        require(sample == objects[pack][start : start + length])
        require(seen == [(206, f"bytes {start}-{start + length - 1}/{len(objects[pack])}")])
        result["range_bytes"] = len(sample)

        result["step"] = "competing_updates"
        gate = threading.Barrier(2, timeout=10)

        def compete(value):
            gate.wait()
            return update(tag, value)

        with ThreadPoolExecutor(max_workers=2) as pool:
            replies = list(pool.map(compete, candidates))
        winners = [i for i, (etag, _) in enumerate(replies) if etag]
        result["winners"] = len(winners)
        require(len(winners) == 1)
        winner = winners[0]
        result["winner_http"] = replies[winner][1]
        result["loser_http"] = replies[1 - winner][1]
        require(result["loser_http"] in (409, 412))
        final = (candidates[winner], replies[winner][0])
        require(final[1] != tag and store.read_ref(REF) == final)

        result["step"] = "stale_update"
        _, result["stale_http"] = update(tag, candidates[1 - winner])
        require(result["stale_http"] == 412 and store.read_ref(REF) == final)
        result["step"] = "readback"
        reader = Repo(store, workers=1)
        for pin in (base, *candidates):
            reader.snapshot(pin.decode()).verify()
        result["step"] = "inventory"
    finally:
        items = inventory()
        result.update(objects_left=len(items), bytes_left=sum(items.values()))
    require(items == allowed)
    result.update(ok=True, step="complete", previous_ref_bytes=len(base))


class Options(argparse.ArgumentParser):
    def error(self, message):
        self.exit(2, "Use --s3-scratch s3://bucket/dedicated-prefix --write-scratch\n")


def main(argv=None):
    parser = Options(description=__doc__, allow_abbrev=False)
    parser.add_argument("--s3-scratch", required=True, help="dedicated private S3 test prefix")
    parser.add_argument(
        "--write-scratch",
        action="store_true",
        required=True,
        help="authorize writes under one generated child and retain the objects",
    )
    args = parser.parse_args(argv)
    match = SCRATCH.fullmatch(args.s3_scratch)
    if not match or len(match[2]) > 850 or ".." in match[1]:
        parser.error("invalid scratch URI")
    child = "astra-check-" + secrets.token_hex(16)
    result = {"ok": False, "run": child, "step": "sdk", "objects_left": None, "bytes_left": None}
    try:
        # Only emit the fields below. Even SDK warnings can include private URLs.
        with (
            open(os.devnull, "w") as sink,
            contextlib.redirect_stdout(sink),
            contextlib.redirect_stderr(sink),
            contextlib.closing(client()) as s3,
        ):
            result["step"] = "endpoint"
            check(s3, match[1], match[2] + "/" + child, result)
    except Exception as exc:  # noqa: BLE001
        response = getattr(exc, "response", None)
        if isinstance(response, dict) and isinstance(response.get("ResponseMetadata"), dict):
            status = response["ResponseMetadata"].get("HTTPStatusCode")
            if type(status) is int and 100 <= status <= 599:
                result["error_http"] = status
        result["ok"] = False
    print(json.dumps(result, sort_keys=True))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
