"""Exercise the compiled Blood CLI against a private loopback S3 emulator.

From the project root:

    python3 -m pip install 'boto3>=1.36' 'moto[server]>=5.2,<6'
    python3 store/s3_test.py ./drift

Use a virtual environment whose python3 resolves to the same interpreter
on PATH. This test requires no account or access to an external bucket.
"""

import logging
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

import boto3
from botocore.config import Config
from moto.server import ThreadedMotoServer

BUCKET = "drift-test"
PREFIX = "integration"


def require(condition, message):
    if not condition:
        raise AssertionError(message)


def exercise(binary, endpoint, directory):
    # No AWS profiles, proxies or credential providers from the user's environment.
    env = {
        k: v
        for k, v in os.environ.items()
        if k in {"PATH", "PYTHONPATH", "LD_LIBRARY_PATH", "LANG", "VIRTUAL_ENV", "LC_ALL"}
    }
    env.update(
        HOME=str(directory),
        TMPDIR=str(directory),
        AWS_ACCESS_KEY_ID="testing",
        AWS_SECRET_ACCESS_KEY="testing",
        AWS_DEFAULT_REGION="us-east-1",
        AWS_EC2_METADATA_DISABLED="true",
        AWS_ENDPOINT_URL_S3=endpoint,
        AWS_ENDPOINT_URL=endpoint,
        AWS_CONFIG_FILE=os.devnull,
        AWS_SHARED_CREDENTIALS_FILE=os.devnull,
        DRIFT_S3_BRIDGE=str(Path(__file__).resolve().with_name("s3_bridge.py")),
        NO_PROXY="127.0.0.1,localhost",
    )
    client = boto3.Session(
        aws_access_key_id="testing",
        aws_secret_access_key="testing",
        region_name="us-east-1",
    ).client("s3", endpoint_url=endpoint, config=Config(proxies={}))
    client.create_bucket(Bucket=BUCKET)

    def run(*args, expect=0):
        result = subprocess.run(
            [binary, "--store", f"s3://{BUCKET}/{PREFIX}", *args],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=120,
            env=env,
            cwd=directory,
            check=False,
        )
        require(
            result.returncode == expect,
            f"{args[0]} returned {result.returncode}, expected {expect}: "
            + result.stderr.decode(errors="replace"),
        )
        return result.stdout

    def commit(*args):
        value = run(*args).strip()
        require(re.fullmatch(rb"[0-9a-f]{64}", value), f"invalid commit ID {value!r}")
        return value.decode("ascii")

    def remote_head(name):
        response = client.get_object(Bucket=BUCKET, Key=f"{PREFIX}/refs/{name}")
        return response["Body"].read().decode("ascii")

    source = directory / "src"
    source.mkdir()
    (source / "file.txt").write_bytes(b"alpha\n")
    asset = bytes(range(256)) * 2048
    (source / "asset.bin").write_bytes(asset)
    base = commit("push", str(source))
    require(base == remote_head("main") == commit("head", "main"), "missing initial head")
    run("fork", "main", "next")
    require(remote_head("next") == base, "fork changed the snapshot")
    run("fork", "main", "next", expect=3)
    change = directory / "replacement"
    change.write_bytes(b"bravo\n")
    args = ("replace", "file.txt", str(change), "-b", "next", "--base", base)
    new = commit(*args)
    require(new != base, "no change on replace")
    run(*args, expect=3)
    require(remote_head("next") == new and remote_head("main") == base, "wrong branch")
    part = run("cat", "next", "file.txt", "--offset", "0", "--length", "5")
    require(part == b"bravo", "short or incorrect read")
    # Touch two adjacent frames in a binary asset.
    part = run("cat", "next", "asset.bin", "--offset", "131069", "--length", "8")
    require(part == asset[131069:131077], "cross-frame read failed")
    require(run("cat", "main", "file.txt") == b"alpha\n", "base was overwritten")
    dest = directory / "checkout"
    run("checkout", "next", str(dest))
    require((dest / "file.txt").read_bytes() == b"bravo\n", "wrong checkout")
    require((dest / "asset.bin").read_bytes() == asset, "binary asset changed")
    run("verify", "next")
    print("S3 loopback passed (upload, fork, CAS, conflict, ranges, checkout, verification).")


def main():
    if len(sys.argv) != 2:
        raise SystemExit("usage: python3 store/s3_test.py ./drift")
    binary = Path(sys.argv[1]).resolve(strict=True)
    logging.getLogger("werkzeug").setLevel(logging.ERROR)
    server = ThreadedMotoServer(ip_address="127.0.0.1", port=0, verbose=False)
    server.start()
    try:
        host, port = server.get_host_and_port()
        require(host == "127.0.0.1", "the S3 emulator must listen on loopback only")
        with tempfile.TemporaryDirectory() as tmp:
            exercise(binary, f"http://{host}:{port}", Path(tmp))
    finally:
        server.stop()


if __name__ == "__main__":
    main()
