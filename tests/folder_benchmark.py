"""Measure a synthetic node_modules import on local disk or disposable loopback S3."""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import platform
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from reference.driftfs.repo import Repo
from scripts.astra_folder import run


@contextlib.contextmanager
def repository(root, *, s3):
    if not s3:
        yield Repo(root / "store"), {"store": "local"}
        return
    import gateway_s3

    with patch.dict(os.environ, clear=True):
        os.environ.update(
            HOME=str(root),
            TMPDIR=str(root),
            NO_PROXY="127.0.0.1",
            AWS_ACCESS_KEY_ID="testing",
            AWS_SECRET_ACCESS_KEY="testing",
            AWS_EC2_METADATA_DISABLED="true",
            AWS_DEFAULT_REGION="us-east-1",
            AWS_CONFIG_FILE=os.devnull,
            AWS_SHARED_CREDENTIALS_FILE=os.devnull,
        )
        with gateway_s3.emulator() as (_, _, versions):
            yield Repo(gateway_s3.STORE), {"store": "loopback_s3", **versions}


def generate(source, packages):
    tools = source / ".bin"
    tools.mkdir(parents=True)
    for i in range(packages):
        package = f"@test/fixture-{i:05d}"
        directory = source / package
        directory.mkdir(parents=True)
        for j in range(50):
            name = "cli.js" if not j else f"file-{j}.js"
            data = f"#!/usr/bin/env node\nconsole.log('{i}-{j}')\n".encode()
            (directory / name).write_bytes(data.ljust(4096))
        (directory / "cli.js").chmod(0o755)
        (tools / f"fixture-{i}").symlink_to("../" + package + "/cli.js")


def measure(root, repo, packages):
    source = root / "node_modules"
    generate(source, packages)
    initial = root / "existing"
    initial.mkdir()
    (initial / "keep").write_bytes(b"existing workspace")
    repo.push("main", initial)
    result = {}
    path = "Projects/node_modules"

    def step(action, **args):
        before = repo.io.counts.copy()
        start = time.monotonic()
        report = run(repo, {"action": action, "path": path, **args})
        result[action] = {
            "seconds": round(time.monotonic() - start, 3),
            **(repo.io.counts - before),
        }
        return report

    plan = step("plan", branch="main", source=str(source))
    copied = step(
        "import", branch="main", source=str(source), base=plan["base"], manifest=plan["manifest"]
    )
    verified = step("verify", source=str(source), revision=copied["commit"])
    output = root / "restored"
    restored = step("restore", destination=str(output), revision=copied["commit"])
    if (
        len({r["manifest"] for r in (plan, copied, verified, restored)}) != 1
        or result["plan"].get("puts")
        or result["import"]["refs_puts"] != 1
        or result["verify"]["packs_gets"] != result["import"]["packs_puts"]
        or result["restore"]["packs_gets"] != result["import"]["packs_puts"]
        or repo.snapshot().read("keep") != b"existing workspace"
        or (output / ".bin/fixture-0").read_bytes() != (source / ".bin/fixture-0").read_bytes()
    ):
        raise RuntimeError("folder benchmark invariants failed")
    totals = {key: plan[key] for key in ("bytes", "files", "directories", "links")}
    return {**totals, "operations": result}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--s3", action="store_true", help="use Moto S3 on loopback")
    parser.add_argument("--packages", default=200, type=int, help="50 files per package")
    args = parser.parse_args()
    if args.packages < 1:
        parser.error("choose at least one package")
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        with repository(root, s3=args.s3) as (repo, metadata):
            result = measure(root, repo, args.packages)
            print(
                json.dumps(
                    {
                        "os": platform.system(),
                        "machine": platform.machine(),
                        "python": platform.python_version(),
                        **metadata,
                        **result,
                    },
                    indent=2,
                )
            )


if __name__ == "__main__":
    main()
