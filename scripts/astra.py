#!/usr/bin/env python3
"""Access an Astra FS gateway from a POSIX agent with Python 3.10+.

Set ASTRA_URL and ASTRA_TOKEN_FILE. ASTRA_BRANCH defaults to main.
Use --base ID or --base-from DIR for retryable pushes and --ref ID for repeatable reads.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import http.client
import json
import os
import re
import secrets
import ssl
import stat
import sys
import time
from functools import partial
from pathlib import Path
from urllib.parse import quote, urlencode, urlsplit

COMMIT = re.compile("[0-9a-f]{64}")
BRANCH = re.compile("[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}")
BLOCK = 8 << 20
METADATA = 64 << 20
CLONE = ".astra.json"
DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


class Error(Exception):
    pass


class Conflict(Error):
    pass


class Interrupted(Error):
    delay = 0


def require(ok, message):
    if not ok:
        raise Error(message)


def commit(value):
    require(isinstance(value, str) and COMMIT.fullmatch(value), "expected a lowercase commit ID")
    return value


def branch(value):
    require(
        isinstance(value, str) and BRANCH.fullmatch(value) and not COMMIT.fullmatch(value),
        "invalid branch name",
    )
    return value


def relative(name):
    require(
        isinstance(name, str)
        and "\0" not in name
        and len(name.encode()) <= 4095
        and all(x not in ("", ".", "..") and len(x.encode()) <= 255 for x in name.split("/")),
        "expected a relative UTF-8 path without empty or dot components",
    )
    return name


def number(n):
    return type(n) is int and 0 <= n < (1 << 63)


def encode(value):
    return json.dumps(value, separators=(",", ":")).encode()


def decode(raw):
    def unique(pairs):
        obj = dict(pairs)
        require(len(obj) == len(pairs), "duplicate JSON field")
        return obj

    obj = json.loads(raw.decode("utf-8"), object_pairs_hook=unique)
    require(isinstance(obj, dict), "expected a JSON object")
    return obj


@contextlib.contextmanager
def regular(path, *, directory=None, private=False):
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(path, flags, dir_fd=directory), "rb") as inp:
        info = os.fstat(inp.fileno())
        require(stat.S_ISREG(info.st_mode), "expected a regular file")
        if private:
            require(
                info.st_uid == os.geteuid() and not info.st_mode & 0o077,
                "use a private file owned by this user (chmod 600)",
            )
        yield inp


def endpoint(url):
    require(
        url and url.isascii() and url.isprintable() and not any(c in url for c in " \\?#@%"),
        "set ASTRA_URL to an HTTPS origin or HTTP loopback origin",
    )
    parts = urlsplit(url)
    require(
        parts.hostname
        and parts.path in ("", "/")
        and parts.port != 0
        and not parts.netloc.endswith(":")
        and (
            parts.scheme == "https"
            or (parts.scheme == "http" and parts.hostname in ("127.0.0.1", "::1", "localhost"))
        ),
        "ASTRA_URL must use HTTPS or loopback HTTP without a path or user information",
    )
    return parts


def retry(operation, attempts=4):
    for attempt in range(attempts):
        try:
            return operation()
        except Interrupted as exc:
            if attempt + 1 == attempts:
                raise
            time.sleep(max(exc.delay, 0.25 * 2**attempt))


class Gateway:
    def __init__(self, url, token_file):
        require(token_file, "set ASTRA_TOKEN_FILE to a private bearer token file")
        with regular(token_file, private=True) as stream:
            self.token_stat = os.fstat(stream.fileno())
            raw = stream.read(128)
            require(re.fullmatch(rb"astra_v1_[a-f0-9]{64}(?:\r?\n)?", raw), "invalid token file")
            self._configure(url, raw.strip().decode("ascii"))

    @classmethod
    def session(cls, url, token):
        """Use an in-memory credential supplied over a private app pipe."""
        require(isinstance(token, str) and re.fullmatch("astra_v1_[a-f0-9]{64}", token), "invalid session")
        api = cls.__new__(cls)
        api.token_stat = None
        api._configure(url, token)
        return api

    def _configure(self, url, token):
        parts = endpoint(url)
        self.origin = f"{parts.scheme}://{parts.netloc}"
        self.token = token
        self.read_attempts = 4
        self.track_parents = False
        self.last_transition = None
        self.read_timeout = 90
        self.operation_timeout = None
        self.last_request = None
        if parts.scheme == "https":
            self.conn = http.client.HTTPSConnection(
                parts.hostname, parts.port, context=ssl.create_default_context()
            )
        else:
            host = "127.0.0.1" if parts.hostname == "localhost" else parts.hostname
            self.conn = http.client.HTTPConnection(host, parts.port)

    def close(self):
        self.conn.close()

    def request(self, method, target, *, body=None, headers=None, limit=METADATA, timeout=90,
                error_limits=None):
        if method in ("HEAD", "GET"):
            timeout = min(timeout, self.read_timeout)
        if self.operation_timeout is not None:
            timeout = min(timeout, self.operation_timeout)
        # The gateway releases idle keep-alive sockets after 15 seconds. A
        # mounted client can be idle for hours before an application opens a
        # file or starts a non-repeatable namespace operation.
        now = time.monotonic()
        if self.last_request is not None and now - self.last_request >= 10:
            self.close()
        self.last_request = now
        # Connect directly to the configured origin. Never follow a redirect with credentials.
        fields = {
            "Authorization": "Bearer " + self.token,
            "Accept-Encoding": "identity",
            **(headers or {}),
        }
        try:
            self.conn.timeout = timeout
            if self.conn.sock is not None:
                self.conn.sock.settimeout(timeout)
            self.conn.request(method, "/v1/" + target, body, fields)
            response = self.conn.getresponse()
            # Explicit protocol replies use the same strict framing as file
            # data, with a separate byte limit for each accepted error.
            accepted = error_limits is not None and response.status in error_limits
            if accepted:
                limit = error_limits[response.status]
            elif not 200 <= response.status < 300:
                error = {409: Conflict, 412: Conflict}.get(response.status, Error)
                if response.status in (408, 429, 500, 502, 503, 504):
                    error = Interrupted
                detail = ""
                length = response.getheader("Content-Length", "")
                if method != "HEAD" and re.fullmatch("[0-9]{1,4}", length):
                    with contextlib.suppress(Error, ValueError, KeyError, RecursionError):
                        text = decode(response.read(int(length)))["error"]
                        if isinstance(text, str):
                            detail = " " + json.dumps(text.replace(self.token, "[redacted]")[:512])
                failure = error(f"gateway returned HTTP {response.status}{detail}")
                delay = response.getheader("Retry-After", "")
                if isinstance(failure, Interrupted) and re.fullmatch("[0-9]{1,2}", delay):
                    failure.delay = min(15, int(delay))
                raise failure
            require(
                response.status == (206 if "Range" in fields else 200)
                or (method in ("POST", "PUT") and response.status == 201)
                or accepted,
                "unexpected response status",
            )
            length = response.getheader("Content-Length", "")
            require(
                re.fullmatch("[0-9]{1,19}", length)
                and not response.getheader("Transfer-Encoding")
                and response.getheader("Content-Encoding", "identity") == "identity",
                "expected a fixed-length identity response",
            )
            require(int(length) <= limit, "response exceeds the request budget")
            data = response.read()
            if method != "HEAD" and len(data) != int(length):
                raise Interrupted("incomplete gateway response")
            return response, data
        except ssl.SSLCertVerificationError:
            self.close()
            raise Error("gateway TLS certificate verification failed") from None
        except (OSError, http.client.HTTPException):
            self.close()
            raise Interrupted("gateway connection failed or timed out") from None
        except BaseException:
            self.close()
            raise

    def json(self, target, payload=None, *, repeat=True, timeout=90, headers=None):
        def once():
            if payload is None:
                return self.request("GET", target, headers=headers)
            return self.request(
                "POST",
                target,
                body=encode(payload),
                headers={"Content-Type": "application/json", **(headers or {})},
                timeout=timeout,
            )

        _, raw = retry(once, self.read_attempts) if repeat else once()
        return decode(raw)

    def head(self, ref):
        query = {"ref": ref}
        if self.track_parents:
            query["parents"] = "1"
        value = self.json("head?" + urlencode(query))
        pin = commit(value["commit"])
        require(not COMMIT.fullmatch(ref) or ref == pin, "gateway changed the pinned commit")
        self.last_transition = None
        if self.track_parents:
            parents = value["parents"]
            require(isinstance(parents, list) and len(parents) <= 2, "invalid head parents")
            if parents:
                self.last_transition = commit(parents[0]), pin
        return pin

    def tree(self, ref):
        tree = self.json("tree?" + urlencode({"ref": ref}))
        validate_tree(tree)
        require(not COMMIT.fullmatch(ref) or ref == tree["commit"], "wrong snapshot")
        return tree

    def info(self, pin, path):
        name = resource(pin, path)
        response, _ = retry(lambda: self.request("HEAD", name, limit=(1 << 63) - 1), self.read_attempts)
        return int(response.getheader("Content-Length")), etag(response, pin)

    def read_small(self, pin, candidates):
        """Verify one bounded batch of (path, size, content_id) tuples in caller order."""
        pin = commit(pin)
        selected, total = {}, 0
        # Count escaped paths incrementally to avoid re-encoding the growing array.
        length = len(encode({"commit": pin, "paths": []}))
        for path, size, content_id in candidates:
            if not 0 < size <= 16 << 10:
                continue
            length += len(encode(path)) + (1 if selected else 0)
            if len(selected) >= 2048 or length > 256 << 10 or total + size > 1 << 20:
                break
            require(path not in selected, "duplicate small-file path")
            selected[relative(path)] = (size, content_id)
            total += size
        if not selected:
            return {}

        request = encode({"commit": pin, "paths": list(selected)})
        refusal = encode({"error": "unsupported_small_layout"})
        response, body = self.request(
            "POST", "small", body=request, limit=total, timeout=self.read_timeout,
            error_limits={422: len(refusal)},
            headers={"Content-Type": "application/json", "X-Astra-Report-Layout": "1"},
        )
        if response.status == 422:
            # Only a preflight refusal for this exact selection permits lazy reads.
            require(
                response.getheader("Content-Type") == "application/json" and body == refusal
                and response.getheader("X-Astra-Commit") == pin
                and response.getheader("X-Astra-SHA256") is None
                and response.getheader("X-Astra-Request-SHA256") == hashlib.sha256(request).hexdigest(),
                "invalid small-file layout refusal",
            )
            return {}
        require(
            response.status == 200 and response.getheader("Content-Type") == "application/octet-stream"
            and response.getheader("X-Astra-Commit") == pin and isinstance(body, bytes) and len(body) == total
            and response.getheader("X-Astra-SHA256") == hashlib.sha256(body).hexdigest(),
            "invalid small-file response",
        )
        # The tree omits locators. Reconstruct the single-chunk content_id
        # for every file before exposing any of the batch to readers.
        verified = {}
        offset = 0
        for path, (size, content_id) in selected.items():
            data = body[offset:offset + size]
            digest = hashlib.sha256(b"astra-content-v1\0" + hashlib.sha256(data).digest()
                                    + size.to_bytes(8, "big")).hexdigest()
            require(digest == content_id, "small-file content mismatch")
            verified[path] = data
            offset += size
        return verified

    def read(self, pin, path, stream, size, start=0, length=None, tag=None):
        name = resource(pin, path)
        stop = size if length is None else start + length
        while start < stop:
            end = min(start + BLOCK, stop) - 1
            headers = {"Range": f"bytes={start}-{end}"}
            if tag is not None:
                headers["If-Match"] = tag
            response, data = retry(
                partial(self.request, "GET", name, headers=headers, limit=end + 1 - start),
                self.read_attempts,
            )
            current = etag(response, pin)
            require(
                (tag is None or tag == current)
                and len(data) == end + 1 - start
                and response.getheader("Content-Range") == f"bytes {start}-{end}/{size}"
                and response.getheader("X-Astra-SHA256") == hashlib.sha256(data).hexdigest(),
                "gateway returned a different file or byte range",
            )
            tag = current
            require(stream.write(data) == len(data), "short local write")
            start = end + 1


def etag(response, pin):
    require(response.getheader("X-Astra-Commit") == pin, "gateway served the wrong commit")
    tag = response.getheader("ETag", "")
    require(re.fullmatch(r'"[!#-~]{1,256}"', tag), "missing strong file ETag")
    return tag


def resource(pin, path):
    return "file?" + urlencode({"ref": pin, "path": relative(path)})


def validate_tree(tree):
    commit(tree["commit"])
    require(isinstance(tree["entries"], list), "expected tree entries")
    paths = {"": "dir"}
    for item in tree["entries"]:
        path = relative(item["path"])
        kind = item["kind"]
        require(
            path not in paths
            and kind in ("file", "dir", "link")
            and (kind != "file" or number(item["size"])),
            "invalid or duplicate tree entry",
        )
        paths[path] = kind
    require(
        all(paths.get(path.rpartition("/")[0]) == "dir" for path in paths),
        "missing or invalid parent directory",
    )


@contextlib.contextmanager
def folder(root, parts=()):
    fd = os.open(root, DIRECTORY) if isinstance(root, Path) else os.dup(root)
    try:
        for part in parts:
            with contextlib.suppress(FileExistsError):
                os.mkdir(part, mode=0o700, dir_fd=fd)
            child = os.open(part, DIRECTORY, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


@contextlib.contextmanager
def output(directory, name):
    # Stage next to the destination. A hard link publishes complete bytes without replacing
    # any existing file, including one created by a competing writer during the download.
    try:
        os.stat(name, dir_fd=directory, follow_symlinks=False)
    except FileNotFoundError:
        pass
    else:
        raise Error(f"destination already exists: {name!r}")
    temp = ".astra-part-" + secrets.token_hex(16)
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW
    fd = os.open(temp, flags, 0o600, dir_fd=directory)
    try:
        with os.fdopen(fd, "wb") as stream:
            yield stream
            stream.flush()
            os.fsync(stream.fileno())
        os.link(temp, name, src_dir_fd=directory, dst_dir_fd=directory, follow_symlinks=False)
    finally:
        os.unlink(temp, dir_fd=directory)


def budget(amount, maximum):
    require(maximum is None or amount <= maximum, f"selected {amount} bytes exceeds --max-bytes")


def download(api, args):
    ref = args.ref or args.branch
    pin = ref if COMMIT.fullmatch(ref) else api.head(ref)
    size, tag = api.info(pin, args.path)
    length = size - args.offset if args.length is None else args.length
    require(
        number(args.offset) and number(length) and args.offset + length <= size,
        "requested byte range outside the file",
    )
    budget(length, args.max_bytes)
    with contextlib.ExitStack() as stack:
        if args.output is None:
            require(not sys.stdout.isatty(), "redirect binary output or pass -o FILE")
            stream = sys.stdout.buffer
        else:
            parent = stack.enter_context(folder(args.output.parent))
            stream = stack.enter_context(output(parent, args.output.name))
        api.read(pin, args.path, stream, size, args.offset, length, tag)


def select(tree, requested, maximum):
    wanted = {relative(name) for name in requested}
    entries = {entry["path"]: entry for entry in tree["entries"]}
    require(wanted <= entries.keys(), "selected path missing from snapshot")
    selected = []
    for name, entry in entries.items():
        ancestor = name
        while ancestor and ancestor not in wanted:
            ancestor = ancestor.rpartition("/")[0]
        if ancestor:
            require(entry["kind"] != "link", "sparse export cannot materialize links")
            require(
                all(x.casefold() not in (CLONE, ".git") for x in name.split("/")),
                "reserved local metadata name",
            )
            selected.append(entry)
    total = sum(e["size"] for e in selected if e["kind"] == "file")
    budget(total, maximum)
    return selected, total


def clone_tree(api, target):
    with folder(target) as root, regular(CLONE, directory=root, private=True) as state:
        raw = state.read(METADATA + 1)
        require(len(raw) <= METADATA, "clone metadata is too large")
        metadata = decode(raw)
        require(metadata["origin"] == api.origin, "different gateway than this clone")
        tree = metadata["tree"]
        validate_tree(tree)
        return tree


def workspace(api, args):
    target = args.directory
    if args.action == "pull":
        tree = clone_tree(api, target)
    else:
        tree = api.tree(args.ref or args.branch)
        if args.action == "clone":
            raw = encode({"origin": api.origin, "tree": tree})
            require(len(raw) <= METADATA, "clone metadata is too large")
            target.mkdir(mode=0o700)
            with folder(target) as root, output(root, CLONE) as state:
                state.write(raw)
            return {"commit": tree["commit"], "entries": len(tree["entries"]), "bytes": 0}
    chosen, total = select(tree, args.only, args.max_bytes)
    if args.action == "checkout":
        target.mkdir(mode=0o700)
    files = 0
    with folder(target) as root:
        for entry in chosen:
            path = entry["path"]
            parts = path.split("/")
            if entry["kind"] == "dir":
                with folder(root, parts):
                    continue
            with folder(root, parts[:-1]) as parent, output(parent, parts[-1]) as stream:
                api.read(tree["commit"], path, stream, entry["size"])
                files += 1
    return {"commit": tree["commit"], "files": files, "bytes": total}


def position(reply, size, upload=None, *, metadata=None):
    if metadata is not None and "mode" in metadata:
        require(
            reply.get("path") == metadata["path"]
            and type(reply.get("mode")) is int and reply["mode"] == metadata["mode"]
            and ("mtime" in reply) == ("mtime" in metadata)
            and ("mtime" not in metadata or type(reply["mtime"]) is int and reply["mtime"] == metadata["mtime"])
            and reply.get("commit") != metadata["base"],
            "gateway did not confirm atomic upload metadata",
        )
    identity, chunk, offset = reply["id"], reply["chunk_size"], reply["offset"]
    require(
        isinstance(identity, str)
        and re.fullmatch("[a-f0-9]{32}", identity)
        and (upload is None or identity == upload)
        and number(chunk)
        and 0 < chunk <= BLOCK
        and number(offset)
        and offset <= size,
        "invalid upload state",
    )
    if reply["commit"] is not None:
        commit(reply["commit"])
        require(offset == size, "premature commit")
    return reply


def transfer(api, source, payload, check_source, before_commit=None):
    size = payload["size"]

    def acknowledged(reply, expected=None):
        if "move_from" in payload:
            require(
                reply.get("move_from") == payload["move_from"]
                and reply.get("path") == payload["path"]
                and reply.get("commit") != payload["base"],
                "gateway did not confirm the requested move, inspect the branch before retrying",
            )
        return position(reply, size, expected, metadata=payload)

    state = acknowledged(api.json("uploads", payload))
    upload = state["id"]
    print(f"upload {upload} at byte {state['offset']} of {size}", file=sys.stderr, flush=True)
    path = "uploads/" + upload
    failures = 0
    prepared = False
    while state["commit"] is None:
        offset = state["offset"]
        try:
            if offset < size:
                count = min(size - offset, state["chunk_size"])
                source.seek(offset)
                block = source.read(count)
                require(len(block) == count, "source file shortened during upload")
                headers = {
                    "Content-Type": "application/octet-stream",
                    "X-Astra-SHA256": hashlib.sha256(block).hexdigest(),
                }
                _, raw = api.request("PUT", f"{path}?offset={offset}", body=block, headers=headers)
                state = acknowledged(decode(raw), upload)
                require(state["offset"] == offset + count, "unexpected block acknowledgement")
                if "move_from" in payload:
                    require(state["commit"] is None, "unexpected publication on move block")
            else:
                check_source()
                if not prepared:
                    if before_commit is not None:
                        before_commit()
                    prepared = True
                reply = api.json(path + "/commit", {}, repeat=False, timeout=1260)
                state = acknowledged(reply, upload)
                require(state["commit"] is not None, "missing publication acknowledgement")
            failures = 0
        except Interrupted as exc:
            # The server may already have accepted the block or published the commit.
            # Re-open this exact upload before deciding whether to send anything again.
            if failures >= 3:
                raise
            time.sleep(max(exc.delay, 0.25 * 2**failures))
            state = acknowledged(api.json("uploads", payload), upload)
            require(state["offset"] >= offset, "upload cursor moved backwards")
            failures = failures + 1 if state["offset"] == offset else 0
    return state["commit"]


def stamp(info):
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def add_upload_base(parser, *, required=False):
    group = parser.add_mutually_exclusive_group(required=required)
    default = "" if required else ", defaults to current head"
    group.add_argument("--base", metavar="ID", help="expected branch head" + default)
    group.add_argument(
        "--base-from",
        dest="base",
        type=Path,
        metavar="DIR",
        help="expect the commit pinned by a metadata clone from this gateway",
    )


def resolve_base(api, value):
    if isinstance(value, Path):
        return clone_tree(api, value)["commit"]
    return commit(value)


def push(api, args):
    path = relative(args.path)
    move_from = getattr(args, "move_from", None)
    if move_from is not None:
        require(relative(move_from) != path, "move source and destination must differ")
        require(args.base is not None, "--move-from requires --base ID or --base-from DIR")
    base = resolve_base(api, args.base) if args.base is not None else api.head(args.branch)
    with regular(args.source) as source:
        info = os.fstat(source.fileno())
        require(api.token_stat is None or not os.path.samestat(info, api.token_stat),
                "cannot upload the gateway token file")

        def check_source():
            current = os.stat(args.source, follow_symlinks=False)
            require(stamp(current) == stamp(info), "source changed during upload")

        digest = hashlib.sha256()
        while data := source.read(BLOCK):
            digest.update(data)
        check_source()
        payload = {
            "branch": args.branch,
            "path": path,
            "base": base,
            "size": info.st_size,
            "sha256": digest.hexdigest(),
            "message": args.message if args.message is not None else f"Publish {path}",
        }
        if move_from is not None:
            payload["move_from"] = move_from
        print(f"upload base {base}", file=sys.stderr, flush=True)
        try:
            return transfer(api, source, payload, check_source)
        except Interrupted:
            raise Error(
                f"upload outcome unknown, retry the same command with --base {base}"
            ) from None


def run(api, args):
    command = args.action
    if command == "link":
        path = relative(args.path)
        params = {"path": path}
        if args.at is not None:
            require(
                path.lower().endswith((".mp4", ".mov", ".m4v"))
                and re.fullmatch(r"\d{1,7}(?:\.\d{1,6})?", args.at, flags=re.ASCII)
                and float(args.at) < 3600000,
                "use a video path and nonnegative seconds with up to six decimal places",
            )
            params["at"] = args.at
        pin = api.head(args.ref or args.branch)
        api.info(pin, path)
        # A location, never a credential or a server address.
        return f"astrafs://view/{pin}?" + urlencode(params, quote_via=quote)
    if command == "head":
        return api.head(args.ref or args.branch)
    if command in ("access", "branches", "meter"):
        return api.json(command)
    if command == "cancel":
        require(re.fullmatch("[a-f0-9]{32}", args.id), "expected a lowercase upload ID")
        _, raw = api.request("DELETE", "uploads/" + args.id)
        result = decode(raw)
        require(result["cancelled"] is True, "missing cancellation acknowledgement")
        return result
    if command == "fork":
        new = branch(args.new)
        base = commit(args.base) if args.base is not None else api.head(args.branch)
        try:
            result = api.json("fork", {"base": base, "branch": new}, repeat=False)
        except Interrupted:
            raise Error(f"fork outcome unknown, check head {new} against {base}") from None
        require(result["commit"] == base, "fork returned wrong commit")
        return base
    if command == "log":
        require(1 <= args.limit <= 100, "choose a limit between 1 and 100")
        return api.json("log?" + urlencode({"ref": args.ref or args.branch, "limit": args.limit}))
    if command == "ls":
        tree = api.tree(args.ref or args.branch)
        if args.prefix is not None:
            prefix = relative(args.prefix)
            tree["entries"] = [
                e
                for e in tree["entries"]
                if e["path"] == prefix or e["path"].startswith(prefix + "/")
            ]
        return tree
    if command == "get":
        return download(api, args)
    if command == "push":
        return push(api, args)
    return workspace(api, args)


def arguments():
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        allow_abbrev=False,
    )
    parser.add_argument("-b", "--branch", default=os.getenv("ASTRA_BRANCH", "main"))
    commands = parser.add_subparsers(dest="action", required=True)

    def command(name, help_text):
        return commands.add_parser(name, help=help_text, allow_abbrev=False)

    command("head", "resolve a ref to a commit ID").add_argument("ref", nargs="?")
    command("access", "inspect this token's grant and the gateway upload limit")
    command("branches", "list branch names")
    command("meter", "show gateway-wide transfer counters")
    link = command("link", "make a Mac viewer link at an immutable commit")
    link.add_argument("path")
    link.add_argument("--ref")
    link.add_argument("--at", metavar="SECONDS", help="jump to this time in a movie")
    command("cancel", "discard an unpublished upload").add_argument("id")
    fork = command("fork", "create a branch at a commit")
    fork.add_argument("new")
    fork.add_argument("--base", metavar="ID")
    history = command("log", "show first-parent history")
    history.add_argument("ref", nargs="?")
    history.add_argument("-n", "--limit", type=int, default=20)
    listing = command("ls", "list metadata, optionally under one path")
    listing.add_argument("prefix", nargs="?")
    listing.add_argument("--ref")
    for name, help_text in (
        ("clone", "pin metadata only in a new directory"),
        ("pull", "fetch selected paths from a clone's pinned commit"),
        ("checkout", "export selected paths to a new directory"),
    ):
        work = command(name, help_text)
        work.add_argument("directory", type=Path)
        if name != "pull":
            work.add_argument("--ref")
        if name != "clone":
            work.add_argument("--only", action="append", required=True, metavar="PATH")
            work.add_argument("--max-bytes", type=int)
    get = command("get", "read a file or an exact byte range to stdout or a new file")
    get.add_argument("path")
    get.add_argument("--ref")
    get.add_argument("--offset", type=int, default=0)
    get.add_argument("--length", type=int, help="default is through end of file")
    get.add_argument("--max-bytes", type=int)
    get.add_argument("-o", "--output", type=Path)
    upload = command("push", "publish one file with a conditional branch update")
    upload.add_argument("source", type=Path)
    upload.add_argument("path", help="remote relative path")
    upload.add_argument(
        "--move-from", metavar="OLD_PATH",
        help="rename a remote file and replace its bytes in one commit (requires an explicit base)",
    )
    upload.add_argument("-m", "--message")
    add_upload_base(upload)
    return parser.parse_args()


def main():
    args = arguments()
    try:
        branch(args.branch)
        if getattr(args, "ref", None) is not None and not COMMIT.fullmatch(args.ref):
            branch(args.ref)
        with contextlib.closing(
            Gateway(os.getenv("ASTRA_URL"), os.getenv("ASTRA_TOKEN_FILE"))
        ) as api:
            result = run(api, args)
            if result is not None:
                print(
                    result if isinstance(result, str) else json.dumps(result, separators=(",", ":"))
                )
        return 0
    except (Error, OSError) as exc:
        print(f"astra: {exc}", file=sys.stderr)
        return 3 if isinstance(exc, Conflict) else 1
    except (ValueError, KeyError, TypeError, RecursionError, OverflowError):
        print("astra: invalid URL, metadata or gateway response", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("astra: interrupted", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
