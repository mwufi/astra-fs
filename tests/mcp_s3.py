"""Run the scoped MCP stdio server against loopback Moto with python3 tests/mcp_s3.py ./drift."""

import argparse
import asyncio
import json
import logging
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

import boto3
from botocore.config import Config
from mcp import Client, StdioServerParameters
from moto.server import ThreadedMotoServer

ROOT = Path(__file__).resolve().parents[1]
BUCKET = "astra-mcp"
STORE = f"s3://{BUCKET}/trial"


def require(ok, message):
    if not ok:
        raise AssertionError(message)


async def exercise(binary, work):
    def cli(*args):
        command = [binary, "--store", STORE, *args]
        return subprocess.check_output(
            command, cwd=work, stdin=subprocess.DEVNULL, timeout=45, text=True
        ).strip()

    source = work / "src"
    (source / "workspace").mkdir(parents=True)
    (source / "workspace/input").write_bytes(b"old")
    (source / "input").write_bytes(b"private")
    (source / "workspace-private").write_bytes(b"sibling")
    base = cli("push", source)
    server = str(ROOT / "bridges/agent_mcp.py")
    scope = ["--branch", "agent", "--writable", "--fork-from", "main", "--subtree", "workspace"]
    params = StdioServerParameters(
        command=sys.executable,
        args=[server, "--bin", str(binary), "--store", STORE, *scope],
        env=dict(os.environ),
        cwd=work,
    )
    async with Client(params, read_timeout_seconds=45) as client:

        async def call(name, error=None, **args):
            response = await client.call_tool("astra_" + name, args)
            data = response.structured_content
            require(response.is_error == (error is not None), f"unexpected {name} status")
            require(data and data.get("error") == error, f"unexpected {name} result")
            return data

        await client.list_tools()
        require((await call("head"))["pinned"] == base, "fork pinned the wrong commit")
        listing = await call("list")
        require([row["path"] for row in listing["entries"]] == ["input"], "leaked sibling")
        require((await call("read", path="input"))["data"] == "old", "incorrect virtual root")
        await call("read", "invalid_arguments", path="../workspace-private")
        await call("read", "command_failed", path="workspace-private")

        # A real second CLI advances the whole branch outside the visible subtree.
        outside = work / "external"
        outside.write_bytes(b"changed outside")
        other = cli("replace", "workspace-private", outside, "-b", "agent", "--base", base)
        ops = [
            {"op": "replace", "path": "input", "text": "new"},
            {"op": "create", "path": "output", "base64": "AP8="},
        ]
        stale = await call("apply", "conflict", expected_base=base, ops=ops)
        require(stale["head"] == other and stale["pinned"] == base, "incorrect conflict state")
        hidden = await call("diff", base=base, revision=other)
        require(not hidden["entries"] and hidden["next_after"] is None, "leaked outside diff")
        tip = (await call("apply", expected_base=other, ops=ops))["revision"]
        changes = (await call("diff", base=base))["entries"]
        require(
            changes == [{"op": "M", "path": "input"}, {"op": "A", "path": "output"}],
            "wrong scoped diff",
        )
        require((await call("read", path="input"))["data"] == "new", "missing published bytes")

    # The server is gone. New native processes have no cache and read the origin.
    dest = work / "cold"
    require(cli("checkout", "agent", dest) == tip, "cold reader disagreed on commit")
    files = {p.relative_to(dest).as_posix(): p.read_bytes() for p in dest.rglob("*") if p.is_file()}
    expected = {
        "input": b"private",
        "workspace-private": b"changed outside",
        "workspace/input": b"new",
        "workspace/output": b"\0\xff",
    }
    require(files == expected, "incorrect cold checkout or out-of-scope mutation")
    require(cli("head", "main") == base, "fork mutated main")
    check = json.loads(cli("verify", "agent", "--history"))
    require(check["verified"] == tip and check["commits"] == 3, "unexpected commit history")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary", nargs="?", default=os.environ.get("DRIFT_BIN", ROOT / "drift"))
    binary = Path(parser.parse_args().binary).resolve(strict=True)
    logging.getLogger("werkzeug").setLevel(logging.ERROR)
    with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, clear=True):
        os.environ.update(
            PATH=str(Path(sys.executable).parent) + os.pathsep + os.defpath,
            HOME=tmp,
            TMPDIR=tmp,
            LANG="C.UTF-8",
            NO_PROXY="127.0.0.1,localhost",
            AWS_ACCESS_KEY_ID="testing",
            AWS_SECRET_ACCESS_KEY="testing",
            AWS_DEFAULT_REGION="us-east-1",
            AWS_EC2_METADATA_DISABLED="true",
            AWS_CONFIG_FILE=os.devnull,
            AWS_SHARED_CREDENTIALS_FILE=os.devnull,
            DRIFT_S3_BRIDGE=str(ROOT / "store/s3_bridge.py"),
        )
        server = ThreadedMotoServer(ip_address="127.0.0.1", port=0, verbose=False)
        server.start()
        try:
            host, port = server.get_host_and_port()
            require(host == "127.0.0.1", "Moto must use loopback")
            endpoint = f"http://{host}:{port}"
            os.environ.update(AWS_ENDPOINT_URL=endpoint, AWS_ENDPOINT_URL_S3=endpoint)
            s3 = boto3.Session().client("s3", endpoint_url=endpoint, config=Config(proxies={}))
            s3.create_bucket(Bucket=BUCKET)
            asyncio.run(exercise(binary, Path(tmp)))
        finally:
            server.stop()
    print(
        "MCP on loopback S3 passed (subtree, competing writer, conflict, batch and cold checkout)."
    )


if __name__ == "__main__":
    main()
