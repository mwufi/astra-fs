"""Drop or delay real HTTP traffic from the native client to loopback Moto."""

import contextlib
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import logging
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import threading
import time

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
        if state.fault == "disconnect" and is_pack:
            self.rfile.read(min(512, size))
            state.seen += 1
            self.close_connection = True
            return
        body = self.rfile.read(size)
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
    env = {k: os.environ[k] for k in ("PATH", "LANG", "LC_ALL", "LD_LIBRARY_PATH") if k in os.environ}
    env.update(HOME=str(root), AWS_ACCESS_KEY_ID="testing", AWS_SECRET_ACCESS_KEY="testing",
               AWS_CONFIG_FILE=os.devnull, AWS_SHARED_CREDENTIALS_FILE=os.devnull,
               AWS_DEFAULT_REGION="us-east-1", AWS_EC2_METADATA_DISABLED="true",
               AWS_ENDPOINT_URL_S3=endpoint, AWS_RETRY_MODE="standard", AWS_MAX_ATTEMPTS="2",
               DRIFT_S3_BRIDGE=str(project / "store/s3_bridge.py"),
               DRIFT_STORE="s3://astra-faults/fixture", NO_PROXY="127.0.0.1")
    client = boto3.Session(aws_access_key_id="testing", aws_secret_access_key="testing",
                           region_name="us-east-1").client(
        "s3", endpoint_url="http://%s:%d" % proxy.upstream, config=Config(proxies={})
    )
    client.create_bucket(Bucket="astra-faults")
    src = root / "src"
    src.mkdir()
    (src / "key").write_bytes(b"good")
    edit = root / "edit"
    edit.write_bytes(bytes(range(256)) * 1024)

    def run(*args, status=0):
        result = subprocess.run([binary, *args], env=env, capture_output=True, timeout=25)
        if result.returncode != status:
            raise AssertionError(f"{args} got {result.returncode}, expected {status}: {result.stderr}")
        return result

    def verify(head, value):
        if run("head", "main").stdout.strip() != head:
            raise AssertionError("wrong branch after fault")
        if run("cat", "main", "key").stdout != value:
            raise AssertionError("wrong bytes after fault")
        run("verify", head)

    proxy.fault = "none"
    proxy.publications = 0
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
        print(f"passed {fault}, requests affected {proxy.seen}, ref PUTs {proxy.publications}", flush=True)


def main():
    logging.getLogger("werkzeug").setLevel(logging.ERROR)
    server = ThreadedMotoServer(ip_address="127.0.0.1", port=0, verbose=False)
    server.start()
    try:
        with ThreadingHTTPServer(("127.0.0.1", 0), Proxy) as proxy, tempfile.TemporaryDirectory() as tmp:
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
