#!/usr/bin/env python3
"""Run one Git LFS operation in a trusted worktree using a piped astra-grant."""

from __future__ import annotations

import argparse
import contextlib
import os
import re
import shutil
import signal
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from scripts import astra_r2


def check_owner(path):
    info = path.stat()
    if info.st_uid not in (0, os.geteuid()) or info.st_mode & 0o002:
        raise ValueError("unexpected owner or writable by others")


def executable(path):
    binary = Path(path).resolve(strict=True)
    check_owner(binary)
    if not binary.is_file() or not os.access(binary, os.X_OK):
        raise ValueError("expected an executable")
    return str(binary)


def validate_filter(value):
    # Git LFS treats an empty value as a request to clear a configured filter.
    # Never trim, split on whitespace or discard an invalid pattern.
    if len(value) > 2048:
        raise ValueError
    patterns = value.split(",")
    if len(patterns) > 16:
        raise ValueError
    for pattern in patterns:
        if not re.fullmatch(r"[A-Za-z0-9_.*? /-]{1,256}", pattern):
            raise ValueError
        for part in pattern.split("/"):
            if (not part or part != part.strip() or part.lower() in (".", "..", ".git")
                    or part.startswith("-") or ("**" in part and part != "**")):
                raise ValueError


def operation(command):
    if command[:1] == ["--"]:
        command = command[1:]
    if not command or command[0] not in ("pull", "fetch", "push"):
        raise ValueError
    # Pass each filter as one argv element. Omitted options retain the
    # repository's corresponding lfs.fetchinclude or lfs.fetchexclude.
    seen = set()
    pos = 1
    while pos < len(command) and command[pos].startswith("-"):
        option, _, value = command[pos].partition("=")
        if command[0] == "push" or option not in ("--include", "--exclude") or option in seen:
            raise ValueError
        validate_filter(value)
        seen.add(option)
        pos += 1
    targets = command[pos:]
    if (command[0] == "pull" and len(targets) > 1) or (command[0] == "push" and not targets):
        raise ValueError
    if targets and not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", targets[0]):
        raise ValueError
    for ref in targets[1:]:
        if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_./-]*", ref) or ".." in ref:
            raise ValueError
        if any(not p or p.startswith(".") or p.endswith((".", ".lock")) for p in ref.split("/")):
            raise ValueError
    return command


def transfer(args, command, uri, socket_path):
    # The socket's 0700 parent is removed when the transport closes. Git prepends
    # its exec path to PATH. Give both lookups only these trusted programs.
    private = Path(socket_path).parent
    tools = private / "bin"
    tools.mkdir(mode=0o700)
    for name, binary in (("git", args.git), ("git-lfs", args.git_lfs),
                         ("sh", "/bin/sh"), ("python3", sys.executable)):
        (tools / name).symlink_to(binary)
    env = dict(
        PATH=str(tools), GIT_EXEC_PATH=str(tools), HOME=str(private), TMPDIR=str(private),
        GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT="0",
        GIT_ALLOW_PROTOCOL="", GIT_CEILING_DIRECTORIES=str(args.repo.parent),
        PYTHONSAFEPATH="1", PYTHONNOUSERSITE="1", PYTHONDONTWRITEBYTECODE="1",
    )
    git = [args.git, "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false",
           "-c", "credential.helper="]
    check = subprocess.run(
        [*git, "rev-parse", "--show-toplevel"], cwd=args.repo, env=env,
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=15,
    )
    if check.returncode or check.stdout != os.fsencode(args.repo) + b"\n":
        raise ValueError("expected the worktree root")

    env = dict(env, DRIFT_BIN=args.bin, ASTRA_LFS_STORE=uri, ASTRA_R2_SOCKET=socket_path)
    # Git LFS quotes the path for sh itself. Do not put shell quotes into the
    # value. Empty args also override any previous adapter configuration.
    for option in (
        "lfs.standalonetransferagent=astra", f"lfs.customtransfer.astra.path={args.adapter}",
        "lfs.customtransfer.astra.args=", "lfs.customtransfer.astra.concurrent=false",
        "lfs.customtransfer.astra.direction=both", "lfs.basictransfersonly=false",
        "lfs.url=file:///dev/null", "lfs.pushurl=file:///dev/null", "lfs.skipdownloaderrors=false",
        "filter.lfs.clean=git-lfs clean -- %f", "filter.lfs.smudge=git-lfs smudge -- %f",
        "filter.lfs.process=git-lfs filter-process", "filter.lfs.required=true",
    ):
        git.extend(("-c", option))
    with subprocess.Popen(
        [*git, "lfs", *command], cwd=args.repo, env=env, start_new_session=True,
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    ) as child:
        try:
            return child.wait()
        except BaseException:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(child.pid, signal.SIGKILL)
            raise


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--repo", type=Path, required=True)
    parser.add_argument("--bin", default=ROOT / "drift")
    parser.add_argument("--git", default="/usr/bin/git")
    parser.add_argument("--git-lfs")
    parser.add_argument("command", nargs=argparse.REMAINDER, metavar="ACTION [FILTERS] [REMOTE [REF ...]]")
    args = parser.parse_args(argv)
    try:
        command = operation(args.command)
    except ValueError:
        parser.error("expected pull or fetch with optional --include=GLOBS and --exclude=GLOBS "
                     "before the remote, or push REMOTE [REF ...] without flags")
    if sys.stdin.isatty():
        parser.error("pipe one fresh astra-grant session")
    astra_r2.isolate()
    try:
        args.repo = args.repo.resolve(strict=True)
        marker = args.repo / ".git"
        if not args.repo.is_dir() or marker.is_symlink() or not (marker.is_dir() or marker.is_file()):
            raise ValueError
        check_owner(args.repo)
        check_owner(marker)
        args.bin = executable(args.bin)
        args.adapter = executable(ROOT / "scripts/astra-lfs")
        args.git = executable(args.git)
        args.git_lfs = executable(args.git_lfs or shutil.which(
            "git-lfs", path="/usr/bin:/opt/homebrew/bin:/usr/local/bin"))
        grant = astra_r2.session(sys.stdin.buffer)
        if sys.stdin.buffer.read(1):
            raise ValueError
        # SDK warnings can contain signed headers even when a request succeeds.
        with (open(os.devnull, "w") as sink, contextlib.redirect_stderr(sink),
              contextlib.redirect_stdout(sink), astra_r2.workspace(grant) as (store, uri, path)):
            if not re.fullmatch(rb"[0-9a-f]{64}", store.get("refs/main")):
                raise ValueError
            status = transfer(args, command, uri, path)
        if not status:
            return 0
        print("Astra Git LFS transfer failed.", file=sys.stderr)
        return status if status > 0 else 1
    except KeyboardInterrupt:
        return 130
    except ImportError:
        print("Install the pinned Astra R2 SDK dependencies.", file=sys.stderr)
    except Exception:
        # SDK and Git errors can contain private workspace or account details.
        print("Check the trusted worktree, tools, temporary grant and existing main.", file=sys.stderr)
    return 1


def interrupt(*_):
    raise KeyboardInterrupt


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, interrupt)
    signal.signal(signal.SIGHUP, interrupt)
    sys.exit(main())
