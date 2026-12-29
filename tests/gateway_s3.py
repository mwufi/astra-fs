"""Run an isolated S3-backed agent → Blood gateway → viewer regression on Linux."""

from __future__ import annotations

import argparse
import concurrent.futures
import contextlib
import hashlib
import json
import logging
import os
import re
import select
import subprocess
import sys
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
BUCKET = "astra-gateway-test"
PREFIX = "isolated"
STORE = f"s3://{BUCKET}/{PREFIX}"
ASSET = "renders/scene + 1.bin"
FRAME = 128 << 10
PACK = 16 << 20
SIZE = 3 * PACK
START = (46 << 20) + 37
LENGTH = 1 << 20


def require(condition, message):
    if not condition:
        raise AssertionError(message)


@dataclass(frozen=True)
class Call:
    method: str
    key: str
    status: int
    size: int
    span: str | None
    content_range: str | None
    match: str | None


class Meter:
    """Observe S3 requests at the WSGI boundary, including the SDK subprocesses."""

    def __init__(self, app):
        self.app = app
        self.calls = []
        self.lock = threading.Lock()
        self.serialize = threading.Lock()
        self.race = None
        self.lose_ack = False

    def take(self):
        with self.lock:
            batch, self.calls = self.calls, []
            return batch

    def __call__(self, env, start):
        key = env["PATH_INFO"].removeprefix(f"/{BUCKET}/{PREFIX}/")
        method = env["REQUEST_METHOD"]
        match = env.get("HTTP_IF_MATCH")

        def record(status, headers, exc_info=None):
            fields = {k.lower(): v for k, v in headers}
            event = Call(
                method,
                key,
                int(status.split()[0]),
                int(fields.get("content-length", 0)),
                env.get("HTTP_RANGE"),
                fields.get("content-range"),
                match,
            )
            with self.lock:
                self.calls.append(event)
                # The emulator accepted the update, but the gateway's SDK receives an
                # ambiguous response. A retry must reconcile the receipt, not republish.
                if (
                    self.lose_ack
                    and method == "PUT"
                    and key == "refs/shots"
                    and event.status == 200
                ):
                    self.lose_ack = False
                    return start("503 Service Unavailable", [("Content-Length", "0")], exc_info)
            return start(status, headers, exc_info)

        # Both independent SDK workers have already read the same ETag. Let Moto
        # evaluate the actual HTTP conditions in sequence to avoid emulator races.
        if self.race and method == "PUT" and key == "refs/shots":
            self.race.wait()
            with self.serialize:
                return self.app(env, record)
        return self.app(env, record)


@contextlib.contextmanager
def emulator():
    # Delay all AWS-related imports until the process environment has been cleared.
    import boto3
    import moto
    from moto.server import MotoRequestHandler, create_backend_app
    from werkzeug.serving import make_server

    logging.getLogger("werkzeug").setLevel(logging.ERROR)
    meter = Meter(create_backend_app("s3"))
    with make_server(
        "127.0.0.1", 0, meter, threaded=True, request_handler=MotoRequestHandler
    ) as server:
        endpoint = f"http://127.0.0.1:{server.server_port}"
        os.environ.update(AWS_ENDPOINT_URL=endpoint, AWS_ENDPOINT_URL_S3=endpoint)
        thread = threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True)
        thread.start()
        try:
            with contextlib.closing(boto3.client("s3", endpoint_url=endpoint)) as s3:
                s3.create_bucket(Bucket=BUCKET)
                yield meter, s3, {"moto": moto.__version__, "boto3": boto3.__version__}
        finally:
            server.shutdown()
            thread.join(timeout=5)


def run(argv, *, cwd, env=None, expected=0):
    result = subprocess.run(
        argv,
        cwd=cwd,
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        check=False,
        timeout=180,
    )
    if expected is not None and result.returncode != expected:
        raise AssertionError(
            f"unexpected exit {result.returncode} from {argv}: {result.stderr[-1000:]!r}"
        )
    return result


@contextlib.contextmanager
def gateway(root, binary, *, initialize=False):
    args = [
        sys.executable,
        ROOT / "scripts/astra_gateway.py",
        "--bin",
        binary,
        "--store",
        STORE,
        "--state",
        root / "state",
        "--auth-file",
        root / "clients.json",
        "--port",
        "0",
    ]
    if initialize:
        args.append("--init")
    with subprocess.Popen(
        args, cwd=root, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE
    ) as child:
        try:
            require(select.select([child.stdout], [], [], 60)[0], "gateway startup timed out")
            ready = json.loads(child.stdout.readline())
            require(ready["listen"] == "127.0.0.1" and ready["engine"] == "blood", "wrong engine")
            url = f"http://127.0.0.1:{ready['port']}"

            def cli(*command, actor="worker", expected=0):
                # The CLI sees a bearer file and gateway URL only, never S3 configuration.
                env = {k: os.environ[k] for k in ("HOME", "PATH", "LANG", "TMPDIR")}
                env.update(ASTRA_URL=url, ASTRA_TOKEN_FILE=str(root / f"tokens/{actor}.token"))
                argv = [sys.executable, ROOT / "scripts/astra.py", *command]
                return run(argv, cwd=root, env=env, expected=expected)

            yield cli
        finally:
            child.terminate()
            try:
                child.wait(timeout=30)
            except subprocess.TimeoutExpired:
                child.kill()
                raise
        require(child.returncode == 0, "gateway did not shut down normally")


def generate(source):
    # 384 distinct verification frames with deterministic Gear cuts at 16 MiB.
    keys = []
    with source.open("wb") as stream:
        for index in range(3):
            digest = hashlib.sha256()
            for n in range(index * 128, (index + 1) * 128):
                data = hashlib.sha256(n.to_bytes(4, "little")).digest() * (FRAME // 32)
                digest.update(data)
                stream.write(data)
            h = digest.hexdigest()
            keys.append(f"packs/{h[:2]}/{h}")
    return keys


def check_frames(packs, key, start, length):
    first = (start % PACK) // FRAME * FRAME
    stop = (start % PACK + length + FRAME - 1) // FRAME * FRAME
    batch = 1 << 20
    expected = range(first, stop, batch)
    require(len(packs) == len(expected), "unexpected number of S3 range requests")
    for event, offset in zip(packs, expected, strict=True):
        size = min(batch, stop - offset)
        span = f"{offset}-{offset + size - 1}"
        require(
            event == Call("GET", key, 206, size, "bytes=" + span, f"bytes {span}/{PACK}", None),
            f"wrong S3 pack, range or response: {event}",
        )


def check_seek(events, key):
    packs = [e for e in events if e.key.startswith("packs/")]
    meta = [e for e in events if not e.key.startswith("packs/")]
    check_frames(packs, key, START, LENGTH)
    require(
        {e.key.partition("/")[0] for e in meta} == {"commits", "pages"}
        and all(e.method == "GET" and e.status == 200 and e.size > 0 for e in meta),
        f"unexpected cold metadata reads: {meta}",
    )
    packed = sum(e.size for e in packs)
    metadata = sum(e.size for e in meta)
    return {
        "offset": START,
        "client_bytes": LENGTH,
        "s3_pack_gets": len(packs),
        "s3_pack_bytes": packed,
        "s3_commit_gets": sum(e.key.startswith("commits/") for e in meta),
        "s3_page_gets": sum(e.key.startswith("pages/") for e in meta),
        "s3_metadata_gets": len(meta),
        "s3_metadata_bytes": metadata,
        "s3_overhead_bytes": packed + metadata - LENGTH,
    }


def race(cli, meter, root, pin):
    def submit(name):
        (root / name).write_text(name)
        return cli("-b", "shots", "push", name, "renders/" + name, "--base", pin, expected=None)

    meter.take()
    meter.race = threading.Barrier(2, timeout=45)
    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(submit, ("left", "right")))
    finally:
        meter.race = None
    puts = [e for e in meter.take() if e.method == "PUT" and e.key == "refs/shots"]
    statuses = sorted(e.status for e in puts)
    require(
        statuses == [200, 412] and puts[0].match and puts[0].match == puts[1].match,
        f"expected competing conditional puts, received {puts}",
    )
    require(sorted(r.returncode for r in results) == [0, 3], "expected one stale CLI publication")
    winner = next(r.stdout for r in results if not r.returncode)
    require(cli("head", "shots").stdout == winner, "wrong branch winner")
    names = {e["path"] for e in json.loads(cli("ls", "--ref", "shots").stdout)["entries"]}
    path = "renders/left" if results[0].returncode == 0 else "renders/right"
    require(names == {"renders", ASSET, path}, "partial or lost update")
    return statuses, winner.decode().strip()


def exercise(root, binary, meter, s3):
    def auth(*args):
        run(
            [
                sys.executable,
                ROOT / "scripts/astra_auth.py",
                *args,
                "--auth-file",
                root / "clients.json",
            ],
            cwd=root,
        )

    auth("init", "--output-dir", root / "tokens")
    auth(
        "add",
        "--output-dir",
        root / "tokens",
        "--name",
        "worker",
        "--branch",
        "shots",
        "--subtree",
        "renders",
        "--allow-fork",
    )
    auth("revoke", "--name", "agent")
    source = root / "scene.bin"
    keys = generate(source)
    small = root / "small"
    small.write_bytes(b"test")
    with gateway(root, binary, initialize=True) as cli:
        grant = json.loads(cli("access").stdout)
        require(
            grant["branch"] == "shots" and grant["subtree"] == "renders" and grant["fork"],
            "wrong worker grant",
        )
        require(
            json.loads(cli("access", actor="viewer").stdout)["branch"] is None, "viewer can write"
        )
        base = cli("head").stdout.decode().strip()
        denied = cli("fork", "other", "--base", base, expected=1)
        require(b"HTTP 403" in denied.stderr, "wrong branch creation policy")
        cli("fork", "shots", "--base", base)
        for actor, path in (("worker", "renders-other/file"), ("viewer", ASSET)):
            denied = cli(
                "-b", "shots", "push", small, path, "--base", base, actor=actor, expected=1
            )
            require(b"HTTP 403" in denied.stderr, "wrong upload policy")
        meter.take()
        meter.lose_ack = True
        publish = ("-b", "shots", "push", source, ASSET, "--base", base)
        pin = cli(*publish).stdout.decode().strip()
        require(re.fullmatch("[0-9a-f]{64}", pin) and pin != base, "invalid publication")
        writes = [e for e in meter.take() if e.method == "PUT"]
        require(
            not meter.lose_ack and sum(e.key == "refs/shots" for e in writes) == 1,
            "failed to reconcile the lost publication acknowledgement",
        )
        uploaded = [e.key for e in writes if e.key.startswith("packs/")]
        require(sorted(uploaded) == sorted(keys), "unexpected physical payload layout")
        require(json.loads(cli("meter").stdout)["upload_bytes"] == SIZE, "incorrect upload meter")
        cli("-b", "shots", "push", small, "renders/stale", "--base", base, expected=3)
        statuses, winner = race(cli, meter, root, pin)
        require(cli("head", "main").stdout.decode().strip() == base, "main advanced")

    # Fresh process, no cache, immutable ID, no tree request or checkout before the seek.
    request = ("get", ASSET, "--ref", pin, "--offset", str(START), "--length", str(LENGTH))
    with gateway(root, binary) as cli:
        meter.take()
        segment = cli(*request, actor="viewer").stdout
        seek = check_seek(meter.take(), keys[-1])
        require(seek["s3_commit_gets"] == 1, "read the immutable descriptor twice")
        with source.open("rb") as inp:
            inp.seek(START)
            require(segment == inp.read(LENGTH), "cold segment differs from the source")
        meters = json.loads(cli("meter").stdout)
        require(
            meters["ranges"] == 1 and meters["file_bytes"] == LENGTH and not meters["whole_files"],
            "gateway overfetched",
        )
        meter.take()
        repeated = cli(*request, actor="viewer").stdout
        require(repeated == segment, "repeated read changed the pinned bytes")
        warm_reads = meter.take()
        require(not warm_reads, "warm seek contacted storage")
        require(json.loads(cli("meter").stdout)["file_bytes"] == 2 * LENGTH, "missed warm bytes")
        # An unaligned maximum-size range spans nine native replies. A split
        # inside a frame would cause a duplicate S3 GET at every boundary.
        wide = cli(
            "get", ASSET, "--ref", pin, "--offset", "37", "--length", str(8 << 20), actor="viewer"
        ).stdout
        with source.open("rb") as inp:
            inp.seek(37)
            require(wide == inp.read(8 << 20), "multi-reply read changed the pinned bytes")
        wide_reads = meter.take()
        check_frames(wide_reads, keys[0], 37, len(wide))
        require(cli(*publish).stdout.decode().strip() == pin, "receipt changed after restart")
        require(
            not meter.take() and not json.loads(cli("meter").stdout)["upload_bytes"],
            "receipt replay transferred data or contacted storage",
        )
        require(cli("head", "shots").stdout.decode().strip() == winner, "receipt rolled back head")

    # Leave the S3 checksum valid while breaking the expected frame hash. A fresh Blood
    # reader must reject the response before the gateway emits a single payload byte.
    with source.open("rb") as inp:
        inp.seek(2 * PACK)
        original = inp.read(PACK)
    damaged = bytearray(original)
    damaged[START % PACK + LENGTH - 1] ^= 1
    target = {"Bucket": BUCKET, "Key": PREFIX + "/" + keys[-1]}
    s3.put_object(**target, Body=bytes(damaged))
    with gateway(root, binary) as cli:
        meter.take()
        rejected = cli(*request, actor="viewer", expected=1)
        require(not rejected.stdout and b"HTTP 502" in rejected.stderr, "damaged data was served")
        fetched = {e.span for e in meter.take() if e.key == keys[-1] and e.status == 206}
        require(len(fetched) == seek["s3_pack_gets"], "did not reach the damaged last frame")
        require(not json.loads(cli("meter").stdout)["file_bytes"], "partial corrupt response")
    s3.put_object(**target, Body=original)
    verified = json.loads(
        run([binary, "--store", STORE, "verify", "shots", "--history"], cwd=root).stdout
    )
    require(verified["verified"] == winner and verified["commits"] == 3, "history check failed")
    return {
        "source_bytes": SIZE,
        "cold": seek,
        "warm_s3_gets": len(warm_reads),
        "unaligned_8mib_s3_pack_gets": len(wide_reads),
        "conditional_puts": statuses,
        "lost_ack_recovered": True,
        "replay_upload_bytes": 0,
        "damaged_frame_rejected": True,
        "verified_commits": 3,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary", nargs="?", default=os.getenv("DRIFT_BIN", ROOT / "drift"))
    binary = Path(parser.parse_args().binary).resolve(strict=True)
    with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, clear=True):
        os.environ.update(
            PATH=str(Path(sys.executable).parent) + os.pathsep + os.defpath,
            HOME=tmp,
            TMPDIR=tmp,
            LANG="C.UTF-8",
            NO_PROXY="127.0.0.1",
            AWS_ACCESS_KEY_ID="testing",
            AWS_SECRET_ACCESS_KEY="testing",
            AWS_EC2_METADATA_DISABLED="true",
            AWS_DEFAULT_REGION="us-east-1",
            AWS_CONFIG_FILE=os.devnull,
            AWS_SHARED_CREDENTIALS_FILE=os.devnull,
            DRIFT_S3_BRIDGE=str(ROOT / "store/s3_bridge.py"),
            DRIFT_S3_TIMEOUT="60",
        )
        with emulator() as (meter, s3, versions):
            result = exercise(Path(tmp), binary, meter, s3)
            print(json.dumps({**versions, **result}, sort_keys=True))


if __name__ == "__main__":
    main()
