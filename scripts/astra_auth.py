"""Issue and check bearer credentials for a single Astra FS workspace."""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import hmac
import json
import os
import re
import secrets
import stat
import sys
import tempfile
import time
from dataclasses import dataclass, fields
from pathlib import Path

MAX_BYTES = 1 << 20
NAME = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}")
BRANCH = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}")
HEX = re.compile(r"[0-9a-f]{64}")
BEARER = re.compile(r"(?i:Bearer) +(astra_v1_[0-9a-f]{64})")


def valid_branch(value):
    return isinstance(value, str) and bool(BRANCH.fullmatch(value)) and not HEX.fullmatch(value)


def valid_path(value):
    if not isinstance(value, str) or "\0" in value or len(value) > 4095:
        return False
    try:
        return len(value.encode()) <= 4095 and all(
            part not in ("", ".", "..") and len(part.encode()) <= 255 for part in value.split("/")
        )
    except UnicodeError:
        return False


@dataclass(frozen=True)
class Principal:
    name: str
    id: str
    branch: str | None
    subtree: str | None
    allow_fork: bool
    expires_at: int | None

    def __post_init__(self):
        if not isinstance(self.name, str) or not NAME.fullmatch(self.name):
            raise ValueError("invalid client name")
        if not isinstance(self.id, str) or not HEX.fullmatch(self.id):
            raise ValueError("invalid credential ID")
        if self.branch not in (None, "*") and not valid_branch(self.branch):
            raise ValueError("expected a branch name")
        if self.subtree is not None and not valid_path(self.subtree):
            raise ValueError("expected a relative subtree")
        if type(self.allow_fork) is not bool:
            raise ValueError("invalid fork permission")
        if self.branch is None and (self.subtree is not None or self.allow_fork):
            raise ValueError("subtree and fork permissions require a write branch")
        if self.expires_at is not None and (
            type(self.expires_at) is not int or not 0 < self.expires_at < 1 << 63
        ):
            raise ValueError("invalid expiration")

    def active(self):
        return self.expires_at is None or time.time() < self.expires_at

    def _allows(self, branch):
        return self.active() and valid_branch(branch) and self.branch in ("*", branch)

    def can_write(self, branch: str, path: str) -> bool:
        return (
            self._allows(branch)
            and valid_path(path)
            and (
                self.subtree is None or path == self.subtree or path.startswith(self.subtree + "/")
            )
        )

    def can_fork(self, branch: str) -> bool:
        return self.allow_fork and self._allows(branch)


def _unique(pairs):
    data = dict(pairs)
    if len(data) != len(pairs):
        raise ValueError("duplicate key in credential file")
    return data


def _records(path):
    # Validate the opened inode. Nonblocking open also fails closed on a FIFO.
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or stat.S_IMODE(info.st_mode) not in (0o400, 0o600)
            or info.st_uid != os.geteuid()
            or info.st_nlink > 1
        ):
            raise ValueError("expected a private 0600 or 0400 credential file owned by this user")
        blob = stream.read(MAX_BYTES + 1)
    if len(blob) > MAX_BYTES:
        raise ValueError("credential file too large")
    try:
        data = json.loads(blob.decode("utf-8"), object_pairs_hook=_unique)
    except (ValueError, RecursionError):
        raise ValueError("invalid credential JSON") from None
    if (
        not isinstance(data, dict)
        or data.keys() != {"v", "clients"}
        or type(data["v"]) is not int
        or data["v"] != 1
        or not isinstance(data["clients"], list)
    ):
        raise ValueError("invalid credential file")
    expected = {f.name for f in fields(Principal)} | {"proof"}
    names, ids = set(), set()
    for record in data["clients"]:
        if not isinstance(record, dict) or record.keys() != expected:
            raise ValueError("invalid client record")
        proof = record["proof"]
        if not isinstance(proof, str) or not HEX.fullmatch(proof):
            raise ValueError("invalid client proof")
        client = Principal(**{k: v for k, v in record.items() if k != "proof"})
        if client.name in names or client.id in ids:
            raise ValueError("duplicate client name or credential")
        names.add(client.name)
        ids.add(client.id)
    return data["clients"]


def validate(auth_file: Path) -> None:
    """Raise OSError or ValueError on malformed service configuration at startup."""
    _records(auth_file)


def _proof(token, record):
    # Bind the issued policy to the random token. Editing one grant's scope
    # or expiration without reissuing its credential invalidates that grant.
    payload = json.dumps(record, sort_keys=True, separators=(",", ":")).encode()
    return hmac.new(token, b"astra-auth-v1\0" + payload, "sha256").hexdigest()


def authenticate(auth_file: Path, authorization: str) -> Principal | None:
    """Check one Authorization field. The caller rejects duplicate headers."""
    if not isinstance(authorization, str) or len(authorization) > 128:
        return None
    match = BEARER.fullmatch(authorization)
    if not match:
        return None
    token = match[1].encode("ascii")
    digest = hashlib.sha256(token).hexdigest()
    try:
        records = _records(auth_file)
    except (OSError, ValueError):
        return None
    for record in records:
        if secrets.compare_digest(digest, record["id"]):
            proof = record.pop("proof")
            if not secrets.compare_digest(_proof(token, record), proof):
                return None
            client = Principal(**record)
            return client if client.active() else None
    return None


def _issue(name, branch=None, subtree=None, allow_fork=False, expires_at=None):
    token = ("astra_v1_" + secrets.token_hex(32)).encode("ascii")
    client = Principal(
        name, hashlib.sha256(token).hexdigest(), branch, subtree, allow_fork, expires_at
    )
    if not client.active():
        raise ValueError("expired grant, supply a new --expires-in")
    record = vars(client).copy()
    record["proof"] = _proof(token, record)
    return record, token


def _directory(path, private=False):
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    info = os.fstat(fd)
    if info.st_uid != os.geteuid() or info.st_mode & (0o077 if private else 0o022):
        os.close(fd)
        raise ValueError("use an owner-controlled directory and private 0700 output directory")
    return fd


def _write(fd, data):
    with os.fdopen(fd, "wb") as stream:
        os.fchmod(fd, 0o600)
        stream.write(data)
        stream.flush()
        os.fsync(fd)


def _publish(auth_file, parent, records, output_dir, issued, *, create):
    table = records + [record for record, _ in issued]
    blob = (json.dumps({"v": 1, "clients": table}, indent=2) + "\n").encode()
    if len(blob) > MAX_BYTES:
        raise ValueError("credential file too large")
    fd, tmp = tempfile.mkstemp(dir=auth_file.parent, prefix=".astra-auth-")
    created = []
    try:
        _write(fd, blob)
        _records(tmp)
        if issued:
            out = _directory(output_dir, private=True)
            try:
                for record, token in issued:
                    name = record["name"] + ".token"
                    token_fd = os.open(
                        name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=out
                    )
                    created.append(output_dir / name)
                    _write(token_fd, token + b"\n")
                os.fsync(out)
            finally:
                os.close(out)
        if create:
            os.link(tmp, auth_file)
        else:
            os.replace(tmp, auth_file)
    except BaseException:
        # Leave the tokens intact once the new credential file is visible.
        if os.path.exists(tmp) and os.stat(tmp).st_nlink == 1:
            for path in created:
                path.unlink(missing_ok=True)
        raise
    finally:
        Path(tmp).unlink(missing_ok=True)
    os.fsync(parent)


def _manage(args):
    auth = args.auth_file
    if args.command == "list":
        return [
            {k: v for k, v in record.items() if k not in ("id", "proof")}
            for record in _records(auth)
        ]
    parent = _directory(auth.parent)
    try:
        # Cooperating writers serialize read-modify-replace without a stale lockfile.
        fcntl.flock(parent, fcntl.LOCK_EX)
        issued = []
        ttl = getattr(args, "expires_in", None)
        if ttl is not None and ttl <= 0:
            raise ValueError("expected positive --expires-in seconds")
        expiry = int(time.time()) + ttl if ttl is not None else None
        if args.command == "init":
            if os.path.lexists(auth):
                raise ValueError("credential destination already exists")
            records = []
            issued = [_issue("viewer", expires_at=expiry), _issue("agent", "*", None, True, expiry)]
        else:
            records = _records(auth)
            current = next((r for r in records if r["name"] == args.name), None)
            if args.command in ("add", "grant"):
                if current is not None:
                    raise ValueError("client already exists")
                if args.branch is not None and not valid_branch(args.branch):
                    raise ValueError(
                        "expected an exact branch, use --all-branches for broad access"
                    )
                branch = "*" if args.all_branches else args.branch
                issued = [_issue(args.name, branch, args.subtree, args.allow_fork, expiry)]
            else:
                if current is None:
                    raise ValueError("unknown client")
                records.remove(current)
                if args.command == "rotate":
                    issued = [
                        _issue(
                            args.name,
                            current["branch"],
                            current["subtree"],
                            current["allow_fork"],
                            expiry or current["expires_at"],
                        )
                    ]
        _publish(
            auth,
            parent,
            records,
            getattr(args, "output_dir", None),
            issued,
            create=args.command == "init",
        )
        return {"action": args.command, "clients": len(records) + len(issued)}
    finally:
        os.close(parent)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    sub = parser.add_subparsers(dest="command", required=True)
    for op in ("init", "add", "rotate", "revoke", "list"):
        cmd = sub.add_parser(op, aliases=["grant"] if op == "add" else [], allow_abbrev=False)
        cmd.add_argument("--auth-file", type=Path, required=True)
        if op in ("init", "add", "rotate"):
            cmd.add_argument("--output-dir", type=Path, required=True)
            cmd.add_argument("--expires-in", type=int, metavar="SECONDS")
        if op in ("add", "rotate", "revoke"):
            cmd.add_argument("--name", required=True)
        if op == "add":
            scope = cmd.add_mutually_exclusive_group()
            scope.add_argument("--branch", help="allow writes on one exact branch")
            scope.add_argument("--all-branches", action="store_true")
            cmd.add_argument("--subtree", help="restrict writes to this path and descendants")
            cmd.add_argument("--allow-fork", action="store_true", help="allow fork into scope")
    args = parser.parse_args(argv)
    try:
        print(json.dumps(_manage(args), sort_keys=True))
    except (ValueError, OSError) as exc:
        print(f"astra-auth: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
