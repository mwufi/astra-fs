"""Drop or delay real HTTP traffic from the native client to loopback Moto."""

import contextlib
import http.client
import json
import logging
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import boto3
from botocore.config import Config
from moto.server import ThreadedMotoServer


class Proxy(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def handle_request(self):
        state = self.server
        is_ref = self.path.endswith("/refs/main") and self.command == "PUT"
        is_pack = "/packs/" in self.path and self.command == "PUT"
        size = int(self.headers.get("Content-Length", 0))
        if is_ref:
            state.publications += 1
        if self.command == "GET" and "/packs/" in self.path:
            state.pack_ranges.append(self.headers.get("Range"))
        if state.fault == "disconnect" and is_pack:
            self.rfile.read(min(512, size))
            state.seen += 1
            self.close_connection = True
            return
        body = self.rfile.read(size)
        if state.fault == "competing" and is_ref:
            # Inject a successful competing writer after the adapter obtains
            # its ETag and immediately before forwarding the final PUT.
            state.advance()
            state.seen += 1
        if state.fault == "delay":
            time.sleep(0.04)
            state.seen += 1
        if state.fault == "timeout" and is_pack:
            state.seen += 1
            time.sleep(1.5)
            self.close_connection = True
            return
        if state.fault == "busy" and is_pack:
            state.seen += 1
            self.send_response(503)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        with contextlib.closing(http.client.HTTPConnection(*state.upstream, timeout=10)) as conn:
            conn.request(self.command, self.path, body, dict(self.headers))
            reply = conn.getresponse()
            data = reply.read()
            if state.fault == "lost_ack" and is_ref and 200 <= reply.status < 300:
                state.seen += 1
                self.close_connection = True
                return
            self.send_response(reply.status)
            for header, value in reply.getheaders():
                if header.lower() not in ("connection", "transfer-encoding", "content-length"):
                    self.send_header(header, value)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    do_GET = do_PUT = handle_request


def exercise(binary, root, proxy):
    endpoint = "http://%s:%d" % proxy.server_address
    project = Path(__file__).resolve().parents[1]
    env = {
        k: os.environ[k] for k in ("PATH", "LANG", "LC_ALL", "LD_LIBRARY_PATH") if k in os.environ
    }
    env.update(
        HOME=str(root),
        AWS_ACCESS_KEY_ID="testing",
        AWS_SECRET_ACCESS_KEY="testing",
        AWS_CONFIG_FILE=os.devnull,
        AWS_SHARED_CREDENTIALS_FILE=os.devnull,
        AWS_DEFAULT_REGION="us-east-1",
        AWS_EC2_METADATA_DISABLED="true",
        AWS_ENDPOINT_URL_S3=endpoint,
        AWS_RETRY_MODE="standard",
        AWS_MAX_ATTEMPTS="2",
        DRIFT_S3_BRIDGE=str(project / "store/s3_bridge.py"),
        DRIFT_STORE="s3://astra-faults/fixture",
        NO_PROXY="127.0.0.1",
    )
    client = boto3.Session(
        aws_access_key_id="testing", aws_secret_access_key="testing", region_name="us-east-1"
    ).client("s3", endpoint_url="http://%s:%d" % proxy.upstream, config=Config(proxies={}))
    client.create_bucket(Bucket="astra-faults")
    src = root / "src"
    src.mkdir()
    (src / "key").write_bytes(b"good")
    edit = root / "edit"
    edit.write_bytes(bytes(range(256)) * 1024)

    def run(*args, status=0):
        result = subprocess.run([binary, *args], env=env, capture_output=True, timeout=25)
        if result.returncode != status:
            raise AssertionError(
                f"{args} got {result.returncode}, expected {status}: {result.stderr}"
            )
        return result

    def verify(head, value):
        if run("head", "main").stdout.strip() != head:
            raise AssertionError("wrong branch after fault")
        if run("cat", "main", "key").stdout != value:
            raise AssertionError("wrong bytes after fault")
        run("verify", head)

    proxy.fault = "none"
    proxy.publications = 0
    proxy.pack_ranges = []
    base = run("push", src).stdout.strip()
    verify(base, b"good")
    for fault in ["disconnect", "busy", "timeout", "delay", "lost_ack"]:
        proxy.fault, proxy.seen, proxy.publications = fault, 0, 0
        if fault == "timeout":
            env["DRIFT_S3_TIMEOUT"] = "1"
        if fault == "delay":
            run("verify", base)
        else:
            result = run("replace", "key", edit, "--base", base, status=1)
        if fault == "timeout" and b"ReadTimeoutError" not in result.stderr:
            raise AssertionError(f"expected a read timeout: {result.stderr!r}")
        proxy.fault = "none"
        env.pop("DRIFT_S3_TIMEOUT", None)
        if not proxy.seen:
            raise AssertionError(f"fault {fault} was not exercised")
        if fault == "lost_ack":
            candidate = re.search(rb"Candidate commit: ([a-f0-9]{64})", result.stderr)
            if proxy.publications != 1 or not candidate or b"Check branch" not in result.stderr:
                raise AssertionError(f"unsafe ambiguous write handling {result.stderr}")
            verify(candidate[1], edit.read_bytes())
            run("verify", base)
        else:
            if proxy.publications:
                raise AssertionError("attempted to advance before uploading a pack")
            verify(base, b"good")
        print(
            f"passed {fault}, requests affected {proxy.seen}, ref PUTs {proxy.publications}",
            flush=True,
        )

    base = run("head", "main").stdout.strip()
    items = []
    for name in ["first", "second"]:
        run("fork", base, name)
        manifest = root / "ops"
        manifest.write_text(
            json.dumps({"v": 1, "ops": [{"op": "create", "path": name, "source": "edit"}]})
        )
        commit = run("apply", manifest, "--base", base, "-b", name).stdout.strip().decode()
        items.append({"id": commit, "paths": [name]})
    plan = root / "plan"
    plan.write_text(json.dumps({"v": 1, "proposals": items}))
    args = ("integrate", plan, "--base", base)
    proxy.publications = 0
    run(*args, "--dry-run")
    if proxy.publications:
        raise AssertionError("preview attempted to change the branch")
    result = run(*args).stdout.strip()
    if proxy.publications != 1 or run("head", "main").stdout.strip() != result:
        raise AssertionError("batch must publish exactly once")
    run("verify", result, "--history")
    for name in ["first", "second"]:
        if run("cat", result, name).stdout != edit.read_bytes():
            raise AssertionError("incomplete batch")
    print("passed atomic integration, two proposals and exactly one ref PUT", flush=True)

    # Two existing commits compete with a reviewed integration. The rejected
    # group must never displace the intervening writer.
    branches = ["third", "fourth"]
    for name in branches:
        run("fork", result, name)
        manifest.write_text(
            json.dumps({"v": 1, "ops": [{"op": "create", "path": name, "source": "edit"}]})
        )
        commit = run("apply", manifest, "--base", result, "-b", name).stdout.strip().decode()
        items.append({"id": commit, "paths": [name]})
    plan.write_text(json.dumps({"v": 1, "proposals": items[-2:]}))
    winning = items[-2]["id"].encode()
    proxy.advance = lambda: client.put_object(
        Bucket="astra-faults", Key="fixture/refs/main", Body=winning
    )
    proxy.fault, proxy.publications, proxy.seen = "competing", 0, 0
    lost = run("integrate", plan, "--base", result, status=3)
    proxy.fault = "none"
    if proxy.seen != 1 or proxy.publications != 1 or run("head", "main").stdout.strip() != winning:
        raise AssertionError("batch overwrote concurrent writer")
    candidate = re.search(rb"Candidate commit: ([a-f0-9]{64})", lost.stderr)
    if not candidate or run("cat", candidate[1], "fourth").stdout != edit.read_bytes():
        raise AssertionError("lost staged batch after late conflict")
    run("verify", candidate[1], "--history")
    run("verify", winning, "--history")
    print("passed intervening writer, rejected batch remains recoverable by ID", flush=True)

    run("fork", winning, "review")
    checked = run("replace", "key", src / "key", "--base", winning, "-b", "review").stdout.strip()
    args = ("promote", checked, "--base", winning)
    proxy.publications = 0
    preview = json.loads(run(*args, "--dry-run").stdout)
    if proxy.publications or preview["candidate"].encode() != checked:
        raise AssertionError("promotion preview wrote a ref or returned the wrong candidate")
    proxy.fault, proxy.seen = "lost_ack", 0
    uncertain = run(*args, status=1)
    proxy.fault = "none"
    if (
        proxy.seen != 1
        or proxy.publications != 1
        or b"Candidate commit: " + checked not in uncertain.stderr
    ):
        raise AssertionError("ambiguous promotion must report its ID with no replay")
    verify(checked, b"good")
    run(*args, status=3)
    if proxy.publications != 1:
        raise AssertionError("retry changed an already moved head")
    print("passed exact promotion, dropped acknowledgement and no replay", flush=True)

    tiles = root / "tiles"
    tiles.mkdir()
    for name, value in [("a", b"a"), ("b", b"b"), ("z", b"z")]:
        (tiles / name).write_bytes(value * (4096 if name != "z" else 262144))
    revision = run("push", tiles, "-b", "tiles").stdout.strip()
    selected = root / "selected"
    proxy.pack_ranges.clear()
    run("checkout", revision, selected, "--only", "b", "--only", "a")
    if proxy.pack_ranges != ["bytes=0-8191"]:
        raise AssertionError(f"unexpected sparse HTTP requests: {proxy.pack_ranges}")
    if {p.name: p.read_bytes() for p in selected.iterdir()} != {
        p: (tiles / p).read_bytes() for p in "ab"
    }:
        raise AssertionError("bad sparse selection")
    print("passed sparse two-file checkout, one HTTP range bytes=0-8191", flush=True)


def main():
    logging.getLogger("werkzeug").setLevel(logging.ERROR)
    server = ThreadedMotoServer(ip_address="127.0.0.1", port=0, verbose=False)
    server.start()
    try:
        with (
            ThreadingHTTPServer(("127.0.0.1", 0), Proxy) as proxy,
            tempfile.TemporaryDirectory() as tmp,
        ):
            proxy.upstream = server.get_host_and_port()
            thread = threading.Thread(target=proxy.serve_forever, daemon=True)
            thread.start()
            try:
                exercise(Path(sys.argv[1]).resolve(strict=True), Path(tmp), proxy)
            finally:
                proxy.shutdown()
                thread.join()
    finally:
        server.stop()


if __name__ == "__main__":
    main()
