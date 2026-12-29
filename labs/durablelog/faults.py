"""Black-box recovery checks for the release lab CLI. Uses only disposable files."""

import argparse
import hashlib
import json
import resource
import signal
import subprocess
import tempfile
from pathlib import Path


def require(ok, detail):
    if not ok:
        raise RuntimeError(detail)


def put(root, kind, data):
    digest = hashlib.sha256(data).hexdigest()
    key = f"{kind}/{digest[:2]}/{digest}"
    (root / key).parent.mkdir(parents=True, exist_ok=True)
    (root / key).write_bytes(data)
    return key


def limit_file():
    # Lower only this child process's file size limit, partway through its first append.
    signal.signal(signal.SIGXFSZ, signal.SIG_IGN)
    resource.setrlimit(resource.RLIMIT_FSIZE, (5000, 5000))


def check(binary, root, inject):
    wal = root / "main.wal"
    keys = [put(root, "packs", bytes(range(256)) * 32),
            put(root, "pages", b"metadata"), put(root, "commits", b"descriptor")]

    def cli(op, *args):
        return json.loads(subprocess.check_output([binary, op, root, *args]))

    empty = cli("init")
    append = [binary, "append", root, empty["receipt"], "-", root, *keys]
    failed = subprocess.run(append, capture_output=True, preexec_fn=limit_file)
    require(failed.returncode != 0 and not failed.stdout, "partial write was acknowledged")
    torn = cli("inspect", empty["receipt"])
    require(torn == dict(empty, torn_bytes=5000 - empty["valid_bytes"]), torn)
    require(subprocess.run(append, capture_output=True).returncode != 0, "appended past torn bytes")
    require(cli("repair", empty["receipt"]) == empty, "wrong repair boundary")
    require(wal.stat().st_size == empty["valid_bytes"], "failed to truncate")
    print("Short write, refusal to append and explicit repair passed")

    if inject:
        # Opening the existing log first flushes its file and directory.
        # The third fsync belongs to the candidate batch. The first write(2)
        # sends the reply after pwrite64 and the successful stable barrier.
        fault = "fsync:error=EIO:when=3" if inject == "sync" else "write:error=EIO:signal=SIGKILL:when=1"
        result = subprocess.run(
            ["strace", "-e", "trace=fsync,write,pwrite64", "-e", f"inject={fault}",
             "-o", root / "trace", *append], capture_output=True,
        )
        trace = (root / "trace").read_text()
        require(result.returncode != 0 and not result.stdout, trace)
        require("pwrite64(" in trace and trace.count("fsync(") == 3, trace)
        if inject == "reply":
            require("write(1," in trace and "killed by SIGKILL" in trace, trace)
        else:
            require("EIO" in trace and "INJECTED" in trace, trace)
        # Simulated EIO skips the actual syscall, leaving a complete batch
        # in the OS cache. A real writeback error can lose or corrupt data.
        saved = cli("inspect")
        print(f"Unacknowledged {inject} fault recovered a complete batch")
    else:
        saved = json.loads(subprocess.check_output(append))

    require(saved["head"] == keys[-1].split("/")[-1] and saved["objects"] == 3, saved)
    require(cli("inspect", saved["receipt"]) == saved, "replay changed result")
    for key in keys:
        data = subprocess.check_output([binary, "get", root, key])
        require(data == (root / key).read_bytes(), key)
    before = wal.read_bytes()
    require(subprocess.run(append, capture_output=True).returncode != 0, "accepted stale receipt")
    require(wal.read_bytes() == before, "duplicate publication")
    print("Reopen, historical reads and stale receipt refusal passed")


def checkpoint_faults(binary, root):
    empty = json.loads(subprocess.check_output([binary, "init", root]))
    commit = put(root, "commits", b"prefix")
    state = json.loads(subprocess.check_output(
        [binary, "append", root, empty["receipt"], "-", root, commit]
    ))
    seal = [binary, "seal", root, state["receipt"]]
    # Two syncs stabilize the prefix. Flush the checkpoint and staging
    # directory before the final rename, then sync the parent.
    for call in (3, 4, 5):
        failure = subprocess.run(
            ["strace", "-e", "trace=fsync", "-e", f"inject=fsync:error=EIO:when={call}",
             "-o", root / "trace", *seal], capture_output=True,
        )
        require(failure.returncode and not failure.stdout and "INJECTED" in (root / "trace").read_text(),
                "checkpoint sync error acknowledged")
        require((root / "active/tail.wal").exists() == (call == 5), "wrong checkpoint visibility")
        ordinary = subprocess.run([binary, "inspect", root], capture_output=True)
        require(bool(ordinary.returncode) == (call == 5), "unsealed writer exposed")
    pin = json.loads(subprocess.check_output(seal))["pin"]
    pinned = [binary, "--pin", pin]
    next_key = put(root, "commits", b"tail")
    saved = json.loads(subprocess.check_output(
        [*pinned, "append", root, state["receipt"], state["head"], root, next_key]
    ))
    require(json.loads(subprocess.check_output(seal))["pin"] == pin, "pin changed on retry")
    require(json.loads(subprocess.check_output([*pinned, "inspect", root, saved["receipt"]])) == saved,
            "seal retry lost tail")
    print("Pre-rename and post-rename checkpoint sync failures and idempotent retry passed")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary", type=Path)
    parser.add_argument("--inject", action="store_true", help="also use Linux strace fault injection")
    options = parser.parse_args()
    for case in ([None, "sync", "reply"] if options.inject else [None]):
        with tempfile.TemporaryDirectory(prefix="log-fault-") as temp:
            check(options.binary.resolve(strict=True), Path(temp), case)
    if options.inject:
        with tempfile.TemporaryDirectory(prefix="seal-fault-") as temp:
            checkpoint_faults(options.binary.resolve(strict=True), Path(temp))
