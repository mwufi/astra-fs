"""Edit one pinned Astra package in an ordinary local Git worktree."""

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

PLANNER = Path(__file__).resolve().parents[2] / "scripts" / "checkout_plan.py"
EDIT = "packages/weather/forecast.txt"
FILES = {EDIT: b"Cloudy\n", "packages/weather/README.md": b"One forecast per line.\n"}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["demo", "start", "publish"])
    parser.add_argument("directory", type=Path)
    parser.add_argument("--bin", type=Path, default=Path("./drift"))
    parser.add_argument("--peer", action="store_true", help="let a peer publish first in demo")
    parser.add_argument("--max-get-bytes", type=int, help="cold checkout limit (default 1024)")
    args = parser.parse_args()
    if args.peer and args.action != "demo":
        parser.error("--peer requires demo")
    if args.max_get_bytes is not None and (args.action == "publish" or args.max_get_bytes < 0):
        parser.error("use a nonnegative checkout limit with start or demo")

    binary = args.bin.resolve(strict=True)
    root = args.directory.absolute()
    work, state, store = root / "work", root / "private", root / "store"
    manifest = state / "manifest.json"
    # The demo never consults a developer's Git configuration, credentials or Astra store.
    env = dict(PATH=os.defpath, HOME=str(state), TMPDIR=str(state), GIT_CONFIG_NOSYSTEM="1",
               GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT="0", GIT_NO_REPLACE_OBJECTS="1")
    drift = [binary, "--store", store]

    def run(*cmd, allowed=(0,)):
        result = subprocess.run(cmd, capture_output=True, env=env, timeout=60)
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
        budget = dict(logical_bytes=1024, gets=3, get_bytes=limit)
        flags = [arg for name in FILES for arg in ("--only", name)]
        result = run(sys.executable, "-IB", PLANNER, "--bin", binary, "--store", store,
                     pin, *flags, "--checkout", work, "--max-logical-bytes", str(budget["logical_bytes"]),
                     "--max-gets", str(budget["gets"]), "--max-get-bytes", str(limit), allowed=(0, 3))
        plan = json.loads(result.stdout)
        if result.returncode:
            print(json.dumps(plan))
            return result.returncode

        git("init", "-q", "--template=", "-b", "task")
        git("add", "--", *FILES)
        git("commit", "-qm", f"Start at Astra {pin}")
        task = dict(pin=pin, paths=plan["paths"], edit=EDIT,
                    git_base=git("rev-parse", "HEAD").decode().strip(),
                    budget=budget, logical_bytes=plan["logical_bytes"],
                    planning=plan["metadata"], checkout=plan["actual"])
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

    with tempfile.TemporaryDirectory(dir=state) as temp:
        payload = Path(temp) / "forecast.txt"
        payload.write_bytes(git("cat-file", "blob", f"{tip}:{EDIT}"))
        result = run(*drift, "replace", EDIT, payload, "--base", pin, allowed=(0, 3))
    if result.returncode:
        print(json.dumps(dict(task, status="conflict", git_tip=tip)))
        return 3
    print(json.dumps(dict(task, status="published", git_tip=tip, commit=result.stdout.decode().strip())))
    return 0


if __name__ == "__main__":
    os.umask(0o077)
    try:
        sys.exit(main())
    except (OSError, ValueError, KeyError, TypeError, RuntimeError, subprocess.TimeoutExpired) as error:
        sys.exit(f"agent-worktree: {error}")
