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
from reference.driftfs.store import Conflict, Missing, S3Store, http_status, s3_config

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

    endpoint = os.getenv("AWS_ENDPOINT_URL_S3")
    return boto3.session.Session().client(
        "s3",
        endpoint_url=endpoint,
        config=s3_config(
            endpoint, connect_timeout=5, read_timeout=15, retries={"total_max_attempts": 1}
        ),
    )


def record_error(result, exc, name="error"):
    # Never copy an SDK message, service-supplied error code or request URL.
    status = http_status(exc)
    if status is not None:
        result[name + "_http"] = status
        result[name] = "throttled" if status == 429 else "http"
    elif isinstance(exc, TimeoutError) or type(exc).__name__ in (
        "ReadTimeoutError",
        "ConnectTimeoutError",
    ):
        result[name] = "timeout"
    elif isinstance(exc, ConnectionError) or type(exc).__name__ in (
        "ConnectionClosedError",
        "EndpointConnectionError",
        "HTTPClientError",
    ):
        result[name] = "transport"
    else:
        result[name] = "check_failed"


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
    responses = threading.local()
    put_http = result["put_http"] = {}

    def fence(params, model, **_):
        require(params.get("Bucket") == bucket)
        if model.name == "ListObjectsV2":
            require(params.get("Prefix") == prefix + "/")
            return
        require(params.get("Key") in allowed)
        if model.name == "PutObject":
            if responses.expected is None:
                require(params.get("IfNoneMatch") == "*" and "IfMatch" not in params)
            else:
                require(params["Key"] == ref and "IfNoneMatch" not in params)
                require(params.get("IfMatch") == responses.expected)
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

    def retain_inventory():
        items = inventory()
        result.update(objects_left=len(items), bytes_left=sum(items.values()))
        return items

    def observe_put(http_response, **_):
        responses.history.append(http_response.status_code)

    def update(label, expected, value):
        responses.expected = expected
        responses.history = put_http[label] = []
        try:
            tag = store.cas(REF, expected, value)
        except Conflict:
            tag = None
        else:
            require(tag and responses.history[-1] == 200)
        require(all(status == 429 for status in responses.history[:-1]))
        return tag, responses.history[-1]

    s3.meta.events.register("before-parameter-build.s3", fence)
    s3.meta.events.register("after-call.s3.PutObject", observe_put)
    result["step"] = "empty_prefix"
    require(not inventory())
    result["step"] = "missing_key"
    try:
        store.read_ref(REF)
    except Missing as exc:
        result["missing_http"] = http_status(exc.__cause__)
        require(result["missing_http"] == 404)
    else:
        raise ValueError("unexpected existing ref")

    try:
        result["step"] = "immutable_puts"
        responses.expected = None
        responses.history = put_http["immutable_puts"] = []
        for name, data in objects.items():
            store.put(name, data)
        require(responses.history.count(200) == len(objects))
        require(all(status in (200, 429) for status in responses.history))
        result["step"] = "create_ref"
        tag, result["create_http"] = update("create", None, base)
        require(tag and store.read_ref(REF) == (base, tag))
        result["step"] = "duplicate_create"
        duplicate, result["duplicate_http"] = update("duplicate", None, candidates[0])
        require(duplicate is None and result["duplicate_http"] == 412)
        require(store.read_ref(REF) == (base, tag))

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

        def compete(index):
            gate.wait()
            return update(f"candidate_{index + 1}", tag, candidates[index])

        with ThreadPoolExecutor(max_workers=2) as pool:
            replies = list(pool.map(compete, range(2)))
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
        stale, result["stale_http"] = update("stale", tag, candidates[1 - winner])
        require(stale is None and result["stale_http"] == 412)
        require(store.read_ref(REF) == final)
        result["step"] = "readback"
        reader = Repo(store, workers=1)
        for pin in (base, *candidates):
            reader.snapshot(pin.decode()).verify()
    except Exception:
        # After both workers finish, report what is visible. Even observing
        # the proposed bytes cannot prove a lost PUT's response or atomicity.
        if result["step"] in (
            "create_ref",
            "duplicate_create",
            "competing_updates",
            "stale_update",
        ):
            try:
                current, _ = store.read_ref(REF)
                labels = {base: "base", candidates[0]: "candidate_1", candidates[1]: "candidate_2"}
                result["ref_readback"] = labels.get(current, "other")
            except Missing:
                result["ref_readback"] = "missing"
            except Exception as exc:  # noqa: BLE001
                record_error(result, exc, "readback_error")
        try:
            retain_inventory()
        except Exception as exc:  # noqa: BLE001
            record_error(result, exc, "inventory_error")
        raise
    result["step"] = "inventory"
    require(retain_inventory() == allowed)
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
        record_error(result, exc)
        result["ok"] = False
    print(json.dumps(result, sort_keys=True))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
