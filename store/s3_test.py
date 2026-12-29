"""Exercise the compiled Blood CLI against a private loopback S3 emulator.

From the project root:

    python3 -m pip install 'boto3>=1.36' 'moto[server]>=5.2,<6'
    python3 store/s3_test.py ./drift

Use a virtual environment whose python3 resolves to the same interpreter
on PATH. This test requires no account or access to an external bucket.
"""

import argparse
import hashlib
import json
import logging
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

import boto3
from botocore.config import Config
from moto.server import ThreadedMotoServer

BUCKET = "drift-test"
PREFIX = "integration"


def require(condition, message):
    if not condition:
        raise AssertionError(message)


def exercise(binary, endpoint, directory, kernel=False):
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
    require(json.loads(run("branches")) == ["main", "next"], "unexpected branch listing")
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
    run("fork", new, "proposal")
    manifest = directory / "ops.json"
    manifest.write_text(json.dumps({"v": 1, "ops": [
        {"op": "mkdir", "path": "agent"},
        {"op": "create", "path": "agent/proposal", "source": "replacement"},
    ]}))
    proposal = commit("apply", manifest, "-b", "proposal", "--base", new)
    run("apply", manifest, "-b", "proposal", "--base", new, expect=3)
    require(run("cat", proposal, "agent/proposal") == b"bravo\n", "wrong applied payload")
    plan = json.loads(run("merge", proposal, "--base", base, "--dry-run"))
    require(plan["status"] == "clean" and remote_head("main") == base, "mutating preview")
    require(json.loads(run("verify", proposal, "--history"))["commits"] == 3,
            "expected full ancestry")

    backup = directory / "backup"
    require(json.loads(run("mirror", proposal, backup))["commits"] == 3,
            "unexpected remote-to-local mirror")
    remote = f"s3://{BUCKET}/mirror"
    result = subprocess.run(
        [binary, "--store", backup, "mirror", "main", remote],
        env=env, capture_output=True, check=True, timeout=90,
    )
    require(json.loads(result.stdout)["mirrored"] == proposal, "local-to-remote mirror")
    result = subprocess.run(
        [binary, "--store", remote, "verify", "main", "--history"],
        env=env, capture_output=True, check=True, timeout=90,
    )
    require(json.loads(result.stdout)["commits"] == 3, "incomplete remote mirror")

    # An already-present object must agree byte for byte before we publish.
    payload = b"intact"
    digest = hashlib.sha256(payload).hexdigest()
    key = f"{PREFIX}/packs/{digest[:2]}/{digest}"
    client.put_object(Bucket=BUCKET, Key=key, Body=b"broken")
    other = directory / "other"
    other.mkdir()
    (other / "key").write_bytes(payload)
    run("push", other, "-b", "invalid", expect=1)
    require("invalid" not in json.loads(run("branches")), "published a corrupted duplicate")
    audit = json.loads(run("audit", "--inventory"))
    require(audit["unreferenced"]["packs"] == 1 and audit["reachable"]["commits"] == 3,
            "incorrect remote reachability report")
    print(
        "S3 loopback passed (upload, fork, CAS, conflict, ranges, checkout, verification).",
        flush=True,
    )
    # Exercise the same overlay and seal sequence even on hosts without /dev/fuse.
    project = Path(__file__).resolve().parents[1]
    sys.path.insert(0, str(project))
    from bridges import mount as bridge

    mnt = directory / "mnt"
    mnt.mkdir()
    run("fork", "next", "mounted")

    def serve(fs, _):
        fh = fs.open("/file.txt", os.O_RDWR)
        require(fs.read(None, 6, 0, fh) == b"bravo\n", "cold mount read failed")
        fs.write(None, b"delta\n", 0, fh)
        fs.fsync(None, False, fh)
        fs.release(None, fh)
        fs.rename("/file.txt", "/published.txt")
        require(remote_head("mounted") == new, "published before clean close")

    with patch.dict(os.environ, env, clear=True), patch("reference.driftfs.mount._serve", serve):
        engine = bridge.Engine(binary, f"s3://{BUCKET}/{PREFIX}")
        bridge.mount(engine, "mounted", mnt, directory / "spool")
    require(run("cat", "mounted", "published.txt") == b"delta\n", "cold overlay check failed")
    require(run("cat", "next", "file.txt") == b"bravo\n", "mutated parent during seal")
    run("verify", "mounted")
    print("S3 loopback overlay passed (kernel event loop substituted).", flush=True)
    if kernel:
        subprocess.run(
            [
                sys.executable,
                project / "tests/live_mount.py",
                binary,
                "--s3-scratch",
                f"s3://{BUCKET}/kernel",
            ],
            env=env,
            cwd=directory,
            check=True,
            stdin=subprocess.DEVNULL,
        )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary")
    parser.add_argument(
        "--mount", action="store_true", help="also use a real kernel mount against Moto"
    )
    opts = parser.parse_args()
    binary = Path(opts.binary).resolve(strict=True)
    logging.getLogger("werkzeug").setLevel(logging.ERROR)
    server = ThreadedMotoServer(ip_address="127.0.0.1", port=0, verbose=False)
    server.start()
    try:
        host, port = server.get_host_and_port()
        require(host == "127.0.0.1", "the S3 emulator must listen on loopback only")
        with tempfile.TemporaryDirectory() as tmp:
            exercise(binary, f"http://{host}:{port}", Path(tmp), opts.mount)
    finally:
        server.stop()


if __name__ == "__main__":
    main()
