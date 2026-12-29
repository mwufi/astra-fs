"""Edit one pinned Astra package in an ordinary local Git worktree."""

import argparse
import contextlib
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PLANNER = ROOT / "scripts" / "checkout_plan.py"
EDIT = "packages/weather/forecast.txt"
README = "packages/weather/README.md"
FILES = {EDIT: b"Cloudy\n", README: b"One forecast per line.\n"}


@contextlib.contextmanager
def workspace(local, remote, expected=None):
    """One stdin grant for the trusted planner and reader, or one conditional write."""
    if not remote:
        yield local, None, None
        return
    if sys.stdin.isatty():
        raise ValueError("pipe a temporary grant on stdin")
    # As in scripts/astra_r2.py, discard ambient SDK settings before import.
    temp = tempfile.gettempdir()
    previous = os.environ.copy()
    os.environ.clear()
    os.environ.update(HOME=os.devnull, TMPDIR=temp, AWS_CONFIG_FILE=os.devnull,
                      AWS_SHARED_CREDENTIALS_FILE=os.devnull, BOTO_CONFIG=os.devnull,
                      AWS_EC2_METADATA_DISABLED="true")
    try:
        if str(ROOT) not in sys.path:
            sys.path.insert(0, str(ROOT))
        from scripts import astra_r2
        import r2

        grant = astra_r2.session(sys.stdin.buffer)
        identity = r2.binding(grant).splitlines()[1].decode()
        if expected is not None and identity != expected:
            raise ValueError("different workspace")
        import boto3
        import r2_native
        from reference.driftfs.store import S3Store, s3_config

        endpoint = grant["endpoint"]
        sdk = boto3.session.Session(
            aws_access_key_id=grant["accessKeyId"], aws_secret_access_key=grant["secretAccessKey"],
            aws_session_token=grant["sessionToken"], region_name="auto",
        )
        config = s3_config(endpoint, retries={"total_max_attempts": 1}, proxies={})
        with contextlib.closing(sdk.client("s3", endpoint_url=endpoint, config=config)) as client:
            origin = S3Store(grant["bucket"], grant["prefix"], client=client)
            target = f"{origin.bucket}/{origin.prefix}"

            methods = {"GET", "PUT"} if expected else {"GET"}

            def restrict(request, **_):
                if request.method not in methods or not request.url.startswith(f"{endpoint}/{target}/"):
                    raise ValueError("request outside task")

            client.meta.events.register("before-send.s3", restrict)
            with r2_native.transport(origin) as socket:
                yield f"s3://{target}", socket, identity
    except Exception:
        # SDK and grant errors must never be copied to an agent transcript.
        raise RuntimeError("private session failed, check the grant and task workspace") from None
    finally:
        os.environ.clear()
        os.environ.update(previous)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["demo", "start", "publish"])
    parser.add_argument("directory", type=Path)
    parser.add_argument("--bin", type=Path, default=Path("./drift"))
    parser.add_argument("--r2", action="store_true", help="use an existing workspace via stdin grant")
    second = parser.add_mutually_exclusive_group()
    second.add_argument("--peer", action="store_true", help="let a peer publish first in demo")
    second.add_argument("--merge", choices=("readme", "forecast"),
                        help="merge a second local task editing this file in demo")
    parser.add_argument("--max-gets", type=int, help="cold checkout GET limit (default 3)")
    parser.add_argument("--max-get-bytes", type=int, help="cold checkout limit (default 1024)")
    args = parser.parse_args()
    if args.r2 and args.action == "demo":
        parser.error("use separate grants with start and publish")
    if (args.peer or args.merge) and args.action != "demo":
        parser.error("--peer and --merge require demo")
    for limit in (args.max_get_bytes, args.max_gets):
        if limit is not None and (args.action == "publish" or not 0 <= limit < 1 << 63):
            parser.error("use a nonnegative checkout limit with start or demo")

    binary = args.bin.resolve(strict=True)
    root = args.directory.absolute()
    work, state, store = root / "work", root / "private", root / "store"
    manifest = state / "manifest.json"
    # The demo never consults a developer's Git configuration, credentials or Astra store.
    env = dict(PATH=os.defpath, HOME=str(state), TMPDIR=str(state), GIT_CONFIG_NOSYSTEM="1",
               GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT="0", GIT_NO_REPLACE_OBJECTS="1")
    drift = [binary, "--store", store]

    def run(*cmd, allowed=(0,), socket=None):
        child = dict(env, ASTRA_R2_SOCKET=socket) if socket else env
        result = subprocess.run(cmd, capture_output=True, stdin=subprocess.DEVNULL, env=child, timeout=60)
        if result.returncode not in allowed:
            raise RuntimeError(result.stderr.decode(errors="replace").strip() or "command failed")
        return result

    def git(*cmd):
        return run("git", "-C", work, "--git-dir", state / "repo.git", "--work-tree", work,
                   "-c", "core.hooksPath=/dev/null", "-c", "user.name=Weather agent",
                   "-c", "user.email=weather@example.invalid", *cmd).stdout

    if args.action != "publish":
        root.mkdir(mode=0o700)
        state.mkdir(mode=0o700)
        if not args.r2:
            # Only the complete synthetic seed is ever pushed.
            with tempfile.TemporaryDirectory(dir=root) as temp:
                src = Path(temp)
                for path, data in FILES.items():
                    (src / path).parent.mkdir(parents=True, exist_ok=True)
                    (src / path).write_bytes(data)
                (src / "unused.bin").write_bytes(bytes(2 << 20))
                # Fixed mtimes keep compressed metadata costs repeatable across runs.
                for path in [*src.rglob("*"), src]:
                    os.utime(path, (1_700_000_000, 1_700_000_000))
                pin = run(*drift, "push", src).stdout.decode().strip()

        limit = 1024 if args.max_get_bytes is None else args.max_get_bytes
        budget = dict(logical_bytes=1024, gets=3 if args.max_gets is None else args.max_gets, get_bytes=limit)
        flags = [arg for name in FILES for arg in ("--only", name)]
        with workspace(store, args.r2) as (target, socket, identity):
            if args.r2:
                head = run(binary, "--store", target, "--stats", "head", "main", socket=socket)
                pin = head.stdout.decode().strip()
                stats = json.loads(head.stderr.splitlines()[-1])
                resolve = {key: stats[key] for key in ("gets", "get_bytes")}
            result = run(sys.executable, "-IB", PLANNER, "--bin", binary, "--store", target,
                         pin, *flags, "--checkout", work, "--max-logical-bytes", str(budget["logical_bytes"]),
                         "--max-gets", str(budget["gets"]), "--max-get-bytes", str(limit),
                         allowed=(0, 3), socket=socket)
        plan = json.loads(result.stdout)
        if result.returncode:
            if args.r2:
                plan["resolve"] = resolve
            print(json.dumps(plan))
            return result.returncode

        git("init", "-q", "--template=", "-b", "task")
        git("add", "--", *FILES)
        git("commit", "-qm", f"Start at Astra {pin}")
        task = dict(pin=pin, paths=plan["paths"], edit=EDIT,
                    git_base=git("rev-parse", "HEAD").decode().strip(),
                    budget=budget, logical_bytes=plan["logical_bytes"],
                    planning=plan["metadata"], checkout=plan["actual"])
        if args.r2:
            task.update(workspace=identity, resolve=resolve)
        manifest.write_text(json.dumps(task, indent=2) + "\n")
        if args.action == "start":
            print(json.dumps(dict(task, status="ready")))
            return 0

        (work / EDIT).write_bytes(b"Sunny\n")
        git("add", "--", EDIT)
        git("commit", "-qm", "Update the forecast")
        if args.peer:
            peer = state / "peer.txt"
            peer.write_bytes(b"Rain\n")
            run(*drift, "replace", EDIT, peer, "--base", pin)

    # Bind publication to the saved Astra pin and one committed regular file.
    task = json.loads(manifest.read_bytes())
    if args.r2 != ("workspace" in task) or (args.r2 and not re.fullmatch("[0-9a-f]{64}", task["workspace"])):
        raise ValueError("local or private session does not match this task")
    pin, base = task["pin"], task["git_base"]
    if (not re.fullmatch("[0-9a-f]{64}", pin) or not re.fullmatch("[0-9a-f]{40}|[0-9a-f]{64}", base)
            or task["paths"] != sorted(FILES) or task["edit"] != EDIT):
        raise ValueError("unexpected task manifest")
    tip = git("rev-parse", "HEAD").decode().strip()
    if git("status", "--porcelain", "--untracked-files=all"):
        raise ValueError("commit the intended edit and clean up the worktree first")
    git("merge-base", "--is-ancestor", base, tip)
    changes = git("diff", "--no-renames", "--name-status", "-z", base, tip)
    if (changes != b"M\0" + EDIT.encode() + b"\0"
            or not git("ls-tree", tip, "--", EDIT).startswith(b"100644 blob ")):
        raise ValueError(f"expected only a regular file edit to {EDIT}")

    if args.merge:
        git("fsck", "--strict", "--full", "--no-progress")
    with tempfile.TemporaryDirectory(dir=state) as temp:
        payload = Path(temp) / "forecast.txt"
        payload.write_bytes(git("cat-file", "blob", f"{tip}:{EDIT}"))
        with workspace(store, args.r2, task.get("workspace")) as (target, socket, _):
            result = run(binary, "--store", target, "replace", EDIT, payload, "--base", pin,
                         allowed=(0, 3), socket=socket)
    if result.returncode:
        print(json.dumps(dict(task, status="conflict", git_tip=tip)))
        return 3
    published = result.stdout.decode().strip()
    report = dict(task, status="published", git_tip=tip, commit=published)
    if args.merge:
        # Both proposals start at the original pin. Only Astra combines them.
        path = README if args.merge == "readme" else EDIT
        peer = state / "second.txt"
        peer.write_bytes(b"Forecasts update daily.\n" if path == README else b"Rain\n")
        run(*drift, "fork", pin, "second")
        proposal = run(*drift, "replace", path, peer, "-b", "second", "--base", pin)
        incoming = proposal.stdout.decode().strip()
        merge = (*drift, "merge", incoming, "--base", published, "--allow-path", path)
        result = run(*merge, "--dry-run", allowed=(0, 3))
        report["preview"] = json.loads(result.stdout)
        if not result.returncode:
            result = run(*merge, allowed=(0, 3))
        if result.returncode:
            report.update(status="conflict")
        else:
            report.update(status="merged", commit=result.stdout.decode().strip())
    print(json.dumps(report))
    return result.returncode


if __name__ == "__main__":
    os.umask(0o077)
    try:
        sys.exit(main())
    except (OSError, ValueError, KeyError, TypeError, RuntimeError, subprocess.TimeoutExpired) as error:
        sys.exit(f"agent-worktree: {error}")
