#!/usr/bin/env python3
"""Run a single trusted Blood command with a short-lived Astra R2 grant."""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "mac/Local")]


def session(stream):
    """Reject ambient credentials, permanent keys, custom endpoints and root prefixes."""
    line = stream.readline(16385)
    if len(line) > 16384 or not line.endswith(b"\n"):
        raise ValueError("expected one grant")
    import r2

    raw = json.loads(line)
    if type(raw) is not dict:
        raise ValueError("expected a grant")
    data = r2.validate(raw)
    if data["initialize"] or not data.get("sessionToken"):
        raise ValueError("temporary credentials required")
    return data


@contextlib.contextmanager
def workspace(grant):
    """Share a single pinned SDK client and prefix-bound socket for this grant."""
    import boto3
    import r2_native

    from reference.driftfs.store import S3Store, s3_config

    endpoint = grant["endpoint"]
    sdk = boto3.session.Session(
        aws_access_key_id=grant["accessKeyId"],
        aws_secret_access_key=grant["secretAccessKey"],
        aws_session_token=grant["sessionToken"],
        region_name="auto",
    )
    config = s3_config(endpoint, retries={"total_max_attempts": 1}, proxies={})
    client = sdk.client("s3", endpoint_url=endpoint, config=config)

    def check_host(request, **_):
        if not request.url.startswith(endpoint + "/"):
            raise ValueError("unexpected R2 endpoint")

    with contextlib.closing(client):
        client.meta.events.register("before-send.s3", check_host)
        store = S3Store(grant["bucket"], grant["prefix"], client=client)
        uri = f"s3://{store.bucket}/{store.prefix}"
        with r2_native.transport(store) as path:
            yield store, uri, path


def run(binary, command, grant):
    binary = binary.resolve(strict=True)
    if not command or not re.fullmatch(r"[a-z][a-z-]*", command[0]):
        raise ValueError("expected a Blood command")
    # The worker only speaks to our local socket for this exact workspace. Never
    # let command options select a second local or remote store or read stdin.
    if any(arg == "--store" or arg.startswith("--store=") for arg in command):
        raise ValueError("store is fixed by the grant")
    with workspace(grant) as (_, uri, _):
        return subprocess.run(
            [str(binary), "--store", uri, *command],
            stdin=subprocess.DEVNULL,
            check=False,
        ).returncode


def isolate():
    os.umask(0o077)
    os.environ.clear()
    os.environ.update(
        HOME=os.devnull,
        AWS_CONFIG_FILE=os.devnull,
        AWS_SHARED_CREDENTIALS_FILE=os.devnull,
        BOTO_CONFIG=os.devnull,
        AWS_EC2_METADATA_DISABLED="true",
    )


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bin", type=Path, default=ROOT / "drift")
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    command = args.command
    if command[:1] == ["--"]:
        command = command[1:]
    if not command or sys.stdin.isatty():
        parser.error("pipe an astra-grant session and supply -- COMMAND [ARGS]")
    isolate()
    try:
        return run(args.bin, command, session(sys.stdin.buffer))
    except ImportError:
        print("Install the pinned R2 SDK dependencies in this interpreter.", file=sys.stderr)
    except Exception:
        # Neither issuer nor SDK errors are safe for command transcripts.
        print("Astra could not open this temporary R2 session.", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
