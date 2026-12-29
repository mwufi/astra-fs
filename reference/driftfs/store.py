"""Object I/O for immutable data and compare-and-swap branch heads.

Keys handed to put() must identify their bytes. Ref validators are opaque,
and may repeat if the same value is published again. Use a unique commit ID
in each new ref value if distinguishing A -> B -> A is important.
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import os
import re
import secrets
import stat
from collections.abc import Iterator
from pathlib import Path
from time import sleep
from typing import Protocol
from urllib.parse import urlsplit


class Conflict(Exception):
    """The ref did not match the requested precondition."""


class Missing(FileNotFoundError):
    """The object does not exist."""


class Store(Protocol):
    def get(self, key: str, offset: int = 0, length: int | None = None) -> bytes: ...
    def put(self, key: str, value: bytes) -> None: ...
    def read_ref(self, key: str) -> tuple[bytes, str]: ...
    def cas(self, key: str, expected: str | None, value: bytes) -> str: ...


def _parts(key: str) -> list[str]:
    parts = key.split("/")
    if any(p in (".", "..") or not re.fullmatch(r"[a-zA-Z0-9._-]+", p) for p in parts):
        raise ValueError(f"invalid object key: {key!r}")
    return parts


def _bounds(offset: int, length: int | None) -> None:
    if offset < 0 or (length is not None and length < 0):
        raise ValueError("negative offset or length")


def _tag(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


_DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


class LocalStore:
    """Private POSIX directory. All publishers must use the same lock protocol."""

    def __init__(self, root: str | Path):
        self.root = Path(root).expanduser().resolve()
        pending = []
        path = self.root
        while not path.exists():
            pending.append(path)
            path = path.parent
        if not path.is_dir():
            raise NotADirectoryError(path)
        for path in reversed(pending):
            path.mkdir(0o700, exist_ok=True)
            fd = os.open(path.parent, _DIR)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)

    @contextlib.contextmanager
    def _parent(self, key: str, create: bool = False) -> Iterator[tuple[int, str]]:
        *dirs, name = _parts(key)
        fd = os.open(self.root, _DIR)
        try:
            # Resolve relative to open directories and refuse symlinks at each step.
            for part in dirs:
                try:
                    child = os.open(part, _DIR, dir_fd=fd)
                except FileNotFoundError:
                    if not create:
                        raise
                    try:
                        os.mkdir(part, 0o700, dir_fd=fd)
                    except FileExistsError:
                        pass  # Concurrent creator. Verify with O_NOFOLLOW below.
                    os.fsync(fd)
                    child = os.open(part, _DIR, dir_fd=fd)
                os.close(fd)
                fd = child
            yield fd, name
        finally:
            os.close(fd)

    def get(self, key: str, offset: int = 0, length: int | None = None) -> bytes:
        _bounds(offset, length)
        try:
            with self._parent(key) as (fd, name):
                obj = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
        except FileNotFoundError as exc:
            raise Missing(key) from exc
        info = os.fstat(obj)
        if not stat.S_ISREG(info.st_mode):
            os.close(obj)
            raise OSError(f"not a regular object: {key}")
        with os.fdopen(obj, "rb") as stream:
            size = info.st_size
            count = size - offset if length is None else length
            if offset + count > size or count < 0:
                raise EOFError(f"range outside {key}")
            stream.seek(offset)
            data = stream.read(count)
            if len(data) != count:
                raise EOFError(f"short read on {key}")
            return data

    def _publish(self, key: str, value: bytes, replace: bool) -> None:
        with self._parent(key, create=True) as (fd, name):
            # ':' is outside the key alphabet, so a user key cannot alias the temp.
            tmp = ".tmp:" + secrets.token_hex(16)
            obj = os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600, dir_fd=fd)
            try:
                with os.fdopen(obj, "wb") as stream:
                    stream.write(value)
                    stream.flush()
                    os.fsync(obj)
                if replace:
                    os.replace(tmp, name, src_dir_fd=fd, dst_dir_fd=fd)
                else:
                    try:
                        os.link(tmp, name, src_dir_fd=fd, dst_dir_fd=fd)
                    except FileExistsError:
                        # A concurrent writer may already have published these bytes.
                        info = os.stat(name, dir_fd=fd, follow_symlinks=False)
                        if (not stat.S_ISREG(info.st_mode) or info.st_size != len(value)
                                or self.get(key) != value):
                            raise OSError(f"invalid existing object: {key}") from None
            finally:
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(tmp, dir_fd=fd)
            os.fsync(fd)

    def put(self, key: str, value: bytes) -> None:
        self._publish(key, value, replace=False)

    def read_ref(self, key: str) -> tuple[bytes, str]:
        value = self.get(key)
        # A case-insensitive volume can resolve a different grant's branch.
        # cas() repeats this exact spelling check under its publication lock.
        with self._parent(key) as (directory, name):
            if name not in os.listdir(directory):
                raise Conflict("branch spelling differs from the stored name")
        return value, _tag(value)

    def cas(self, key: str, expected: str | None, value: bytes) -> str:
        # Open independently on each call so threads also serialize.
        lock = os.open(self.root, _DIR)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                _, current = self.read_ref(key)
            except Missing:
                current = None
            if expected != current:
                raise Conflict(key)
            self._publish(key, value, replace=True)
            return _tag(value)
        finally:
            os.close(lock)


def http_status(exc: Exception) -> int | None:
    """Return only an observed, numeric botocore HTTP status."""
    response = getattr(exc, "response", None)
    if isinstance(response, dict):
        metadata = response.get("ResponseMetadata")
        if isinstance(metadata, dict):
            status = metadata.get("HTTPStatusCode")
            if type(status) is int and 100 <= status <= 599:
                return status
    return None


def _is_error(exc: Exception, status: int, *codes: str) -> bool:
    # Never turn a 403 or 5xx with a misleading error body into a miss or conflict.
    response = getattr(exc, "response", None)
    if not isinstance(response, dict) or http_status(exc) not in (None, status):
        return False
    error = response.get("Error")
    return isinstance(error, dict) and error.get("Code") in (str(status), *codes)


def _single_etag(tag: str) -> str:
    # A successful PUT must yield a validator safe to use on the next update.
    if (
        not isinstance(tag, str)
        or tag in ("", "*")
        or tag.strip() != tag
        or tag.startswith("W/")
        or any(char in tag for char in ",\r\n")
    ):
        raise ValueError("expected a single strong ETag")
    return tag


def s3_config(endpoint, **options):
    """Use the same wire format for the adapter and the compatibility probe."""
    from botocore.config import Config

    host = urlsplit(endpoint).hostname if endpoint else None
    if host and host.endswith(".r2.cloudflarestorage.com"):
        # Send a fixed-length, signed body instead of optional aws-chunked trailers.
        options.update(
            region_name="auto",
            signature_version="s3v4",
            s3={"addressing_style": "path"},
            request_checksum_calculation="when_required",
        )
    return Config(**options)


def _conditional_put(client, args, value, condition, *, immutable=False):
    # Retry only a definite rejection. A timeout or even a 503 may follow a
    # committed PUT. Replaying it can convert a lost acknowledgement to a 412.
    config = getattr(getattr(client, "meta", None), "config", None)
    retries = getattr(config, "retries", None)
    if isinstance(retries, dict) and retries.get("total_max_attempts") != 1:
        raise ValueError("conditional PUT requires SDK total_max_attempts=1")
    for attempt in range(3):
        try:
            return client.put_object(**args, Body=value, **condition)
        except Exception as exc:
            if attempt == 2:
                raise
            if immutable and _is_error(exc, 409, "ConditionalRequestConflict"):
                continue
            if http_status(exc) != 429:
                raise
            # R2 limits writes to a single key to one per second. Spread
            # competing publishers out and decline delays outside our budget.
            headers = exc.response["ResponseMetadata"].get("HTTPHeaders") or {}
            retry_after = str(headers.get("retry-after", headers.get("Retry-After", "0")))
            if not re.fullmatch(r"[0-9]{1,3}", retry_after) or int(retry_after) > 5:
                raise
            sleep(max(2**attempt, int(retry_after)) + secrets.randbelow(250) / 1000)


class S3Store:
    """S3 with conditional PUT. Injected boto3 clients must disable retries."""

    def __init__(self, bucket: str, prefix: str = "", client=None, endpoint_url=None):
        if not re.fullmatch(r"[a-zA-Z0-9._-]+", bucket) or bucket in (".", ".."):
            raise ValueError("expected an S3 bucket name")
        self.bucket = bucket
        self.prefix = prefix.strip("/")
        if self.prefix:
            _parts(self.prefix)
        self._writer = client
        if client is None:
            try:
                import boto3
                from botocore.config import Config
            except ImportError as exc:
                raise RuntimeError("S3 support requires boto3>=1.36") from exc
            endpoint = endpoint_url or os.getenv("AWS_ENDPOINT_URL_S3")
            timeout = int(os.getenv("DRIFT_S3_TIMEOUT", "30"))
            if not 1 <= timeout <= 300:
                raise ValueError("DRIFT_S3_TIMEOUT must be 1..300 seconds")
            config = s3_config(endpoint, connect_timeout=min(10, timeout), read_timeout=timeout)
            client = boto3.client("s3", endpoint_url=endpoint, config=config)
            # Keep SDK retries for reads. Bound all PUT attempts in one place.
            self._writer = boto3.client(
                "s3",
                endpoint_url=endpoint,
                config=config.merge(Config(retries={"total_max_attempts": 1})),
            )
        self.client = client

    def _key(self, key: str) -> dict[str, str]:
        _parts(key)
        return {"Bucket": self.bucket, "Key": f"{self.prefix}/{key}" if self.prefix else key}

    def _read(self, key: str, offset: int, length: int | None) -> tuple[bytes, str]:
        _bounds(offset, length)
        args = self._key(key)
        ranged = offset != 0 or length is not None
        try:
            if length == 0:
                info = self.client.head_object(**args)
                if offset > info["ContentLength"]:
                    raise EOFError(f"range outside {key}")
                return b"", info["ETag"]
            if ranged:
                end = "" if length is None else str(offset + length - 1)
                args["Range"] = f"bytes={offset}-{end}"
            result = self.client.get_object(**args)
        except Exception as exc:
            if _is_error(exc, 404, "NoSuchKey", "NotFound"):
                raise Missing(key) from exc
            if _is_error(exc, 416, "InvalidRange"):
                if length is None and offset:
                    return self._read(key, offset, 0)  # EOF is a valid empty suffix.
                raise EOFError(f"range outside {key}") from exc
            raise
        with contextlib.closing(result["Body"]) as stream:
            if ranged:
                span = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+)", result.get("ContentRange", ""))
                if not span or int(span[1]) != offset:
                    raise OSError(f"endpoint ignored range on {key}")
                count = int(span[3]) - offset if length is None else length
                if int(span[2]) + 1 != offset + count or offset + count > int(span[3]):
                    raise EOFError(f"incomplete range on {key}")
            else:
                count = result["ContentLength"]
            # Bound the response before buffering it for the Blood worker.
            limit = 64 if key.startswith("refs/") else 134_217_728
            if not 0 <= count <= limit or result["ContentLength"] != count:
                raise OSError(f"invalid response length on {key}")
            data = stream.read(count + 1)
            if len(data) != count:
                raise EOFError(f"short read on {key}")
            return data, result["ETag"]

    def get(self, key: str, offset: int = 0, length: int | None = None) -> bytes:
        return self._read(key, offset, length)[0]

    def read_ref(self, key: str) -> tuple[bytes, str]:
        # One GET, so the bytes and validator describe the same version.
        return self._read(key, 0, None)

    def put(self, key: str, value: bytes) -> None:
        try:
            _conditional_put(
                self._writer, self._key(key), value, {"IfNoneMatch": "*"}, immutable=True
            )
        except Exception as exc:
            if not _is_error(exc, 412, "PreconditionFailed"):
                raise
            if self.get(key) != value:
                raise OSError(f"invalid existing object: {key}") from exc

    def cas(self, key: str, expected: str | None, value: bytes) -> str:
        """On transport or server error, reconcile the candidate with the head and history."""
        condition = (
            {"IfNoneMatch": "*"} if expected is None else {"IfMatch": _single_etag(expected)}
        )
        try:
            result = _conditional_put(self._writer, self._key(key), value, condition)
        except Exception as exc:
            if (
                _is_error(exc, 412, "PreconditionFailed")
                or _is_error(exc, 409, "ConditionalRequestConflict")
                or (expected is not None and _is_error(exc, 404, "NoSuchKey"))
            ):
                raise Conflict(key) from exc
            raise
        return _single_etag(result["ETag"])


def open_store(uri: str) -> Store:
    if "://" not in str(uri):
        return LocalStore(uri)
    parsed = urlsplit(str(uri))
    if not parsed.query and not parsed.fragment:
        if parsed.scheme == "s3":
            return S3Store(parsed.netloc, parsed.path)
        if parsed.scheme == "file" and not parsed.netloc and parsed.path:
            return LocalStore(parsed.path)
    raise ValueError("expected a directory or s3://bucket/prefix")
