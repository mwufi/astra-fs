"""Private R2 desktop helper. Only the parent's stdin pipe carries R2 credentials."""

from __future__ import annotations

import contextlib
import errno
import fcntl
import hashlib
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import threading
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parent
ENDPOINT = re.compile(r"https://[0-9a-f]{32}(?:\.(?:eu|us|fedramp))?\.r2\.cloudflarestorage\.com")
PROFILE = ".astra-r2"


class UserError(Exception):
    """Only fixed, safe text may be displayed in the app."""


def unique(pairs):
    data = dict(pairs)
    if len(data) != len(pairs):
        raise ValueError
    return data


def receive(limit):
    line = sys.stdin.buffer.readline(limit + 1)
    try:
        if len(line) > limit or not line.endswith(b"\n"):
            raise ValueError
        result = json.loads(line.decode("utf8"), object_pairs_hook=unique)
        if not isinstance(result, dict):
            raise TypeError
        return result
    except (ValueError, TypeError, RecursionError) as exc:
        raise UserError("Invalid or incomplete R2 request. Reconnect and try again.") from exc


def send(data):
    payload = memoryview((json.dumps(data, allow_nan=False) + "\n").encode())
    while payload:
        payload = payload[os.write(1, payload) :]


def validate(data):
    expected = {"endpoint", "bucket", "prefix", "accessKeyId", "secretAccessKey", "initialize"}
    if (
        not expected <= data.keys() <= expected | {"sessionToken"}
        or type(data["initialize"]) is not bool
    ):
        raise UserError("The R2 profile is incomplete. Check its settings and reconnect.")
    if not all(isinstance(v, str) for k, v in data.items() if k != "initialize"):
        raise UserError("Invalid R2 profile fields.")
    endpoint = data["endpoint"].removesuffix("/")
    if not ENDPOINT.fullmatch(endpoint):
        raise UserError(
            "Enter your Cloudflare R2 S3 endpoint over HTTPS, without a bucket or path."
        )
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{1,61}[a-z0-9]", data["bucket"]):
        raise UserError(
            "Use a 3–63 character R2 bucket name with lowercase letters, digits or dashes."
        )
    prefix = data["prefix"]
    if len(prefix) > 512 or any(
        part in (".", "..") or not re.fullmatch(r"[A-Za-z0-9._-]+", part)
        for part in prefix.split("/")
    ):
        raise UserError(
            "Use a nonempty R2 prefix such as astra or work/astra without a trailing slash."
        )
    for field, limit in (("accessKeyId", 256), ("secretAccessKey", 512), ("sessionToken", 8192)):
        if field == "sessionToken" and not data.get(field):
            continue
        if len(data[field]) > limit or not re.fullmatch(r"[!-~]+", data[field]):
            raise UserError("Check the R2 S3 credentials for missing values or whitespace.")
    data["endpoint"] = endpoint
    return data


def configure_sdk(config, meter=None):
    # No ambient profiles, credential sources, proxies or custom model search paths.
    # Secrets stay in the process-local session, including for the CAS-only client.
    os.environ.clear()
    os.environ.update(
        HOME=os.devnull,
        AWS_CONFIG_FILE=os.devnull,
        AWS_SHARED_CREDENTIALS_FILE=os.devnull,
        BOTO_CONFIG=os.devnull,
        AWS_EC2_METADATA_DISABLED="true",
        AWS_ENDPOINT_URL_S3=config["endpoint"],
    )
    sdk = ROOT / "SDK"
    if not (sdk / "boto3/__init__.py").is_file():
        raise UserError("Install a build of Astra FS that includes R2 support.")
    sys.path.insert(0, str(sdk))
    import boto3
    import botocore.session
    from botocore.config import Config

    target = urlsplit(config["endpoint"])

    def check_host(request, **_):
        url = urlsplit(request.url)
        if (url.scheme, url.netloc) != (target.scheme, target.netloc):
            raise UserError("R2 attempted to redirect the request. Check the endpoint and bucket.")

    session = botocore.session.Session()
    session.set_default_client_config(
        Config(
            signature_version="s3v4",
            s3={"addressing_style": "path"},
            proxies={},
            retries={"mode": "standard", "total_max_attempts": 3},
            request_checksum_calculation="when_required",
            response_checksum_validation="when_required",
        )
    )
    session.register("before-send.s3", check_host)
    if meter is not None:
        meter.install(session)
    boto3.setup_default_session(
        botocore_session=session,
        region_name="auto",
        aws_access_key_id=config["accessKeyId"],
        aws_secret_access_key=config["secretAccessKey"],
        aws_session_token=config.get("sessionToken") or None,
    )


def binding(config):
    # Key rotation must preserve the local upload journal and agent identity.
    namespace = "\n".join(config[key] for key in ("endpoint", "bucket", "prefix"))
    return b"Astra FS R2 v1\n" + hashlib.sha256(namespace.encode()).hexdigest().encode() + b"\n"


def mark(home, data):
    import local

    fd, temporary = tempfile.mkstemp(dir=home, prefix=".profile-")
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, home / PROFILE)
        local.sync(home)
    finally:
        Path(temporary).unlink(missing_ok=True)


def prepare(home, identity):
    import local

    if os.path.lexists(home):
        local.check_private(home, directory=True)
        if any(home.iterdir()):
            return
    home.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=home.parent, prefix=".astra-r2-") as tmp:
        ready = Path(tmp) / "profile"
        ready.mkdir(mode=0o700)
        (ready / "state").mkdir(mode=0o700)
        local.create_access(ready / "access")
        mark(ready, identity + b"pending\n")
        try:
            ready.rename(home)
        except OSError as exc:
            if exc.errno not in (errno.EEXIST, errno.ENOTEMPTY):
                raise
        local.sync(home.parent)


def profile(home, identity):
    import local

    from scripts import astra_auth

    access = home / "access"
    for path in (home, home / "state", access):
        local.check_private(path, directory=True)
    marker = home / PROFILE
    local.check_private(marker)
    with marker.open("rb") as stream:
        state = stream.read(len(identity) + 16)
    if state not in (identity + b"ready\n", identity + b"pending\n"):
        raise UserError(
            "This local profile belongs to another R2 workspace. Use a separate profile."
        )
    auth = access / "clients.json"
    local.check_private(auth)
    for name, scope in (("agent", "*"), ("viewer", None)):
        token = access / (name + ".token")
        local.check_private(token)
        with token.open("rb") as stream:
            bearer = stream.read(256).decode("ascii").strip()
        who = astra_auth.authenticate(auth, "Bearer " + bearer)
        if who is None or who.name != name or who.branch != scope or who.subtree is not None:
            raise UserError("The local R2 access tokens are missing or invalid.")
    return state == identity + b"ready\n"


def check_workspace(repo, initialize, stopping):
    from reference.driftfs.store import Missing

    if initialize:
        store = repo.io.store
        prefix = store.prefix + "/"
        page = store.client.list_objects_v2(Bucket=store.bucket, Prefix=prefix, MaxKeys=1)
        if (
            page.get("ResponseMetadata", {}).get("HTTPStatusCode") != 200
            or page.get("Name") != store.bucket
            or page.get("Prefix") != prefix
            or page.get("IsTruncated") is not False
            or page.get("KeyCount") != 0
            or page.get("Contents")
            or page.get("CommonPrefixes")
            or page.get("NextContinuationToken")
        ):
            raise UserError(
                "R2 did not confirm an empty prefix. Connect without creating or use a new prefix."
            )
        # Repo.push(base=None) checks again and uses If-None-Match on the ref.
        if stopping.is_set():
            raise UserError("Workspace creation cancelled.")
        with tempfile.TemporaryDirectory() as empty:
            repo.push("main", empty, message="Create private R2 workspace")
    try:
        head, _ = repo.head("main")
    except Missing as exc:
        raise UserError(
            "No main branch found. Check your prefix or create a new workspace in an empty prefix."
        ) from exc
    try:
        repo.snapshot(head)
    except Missing as exc:
        raise UserError(
            "The R2 workspace is missing its latest commit. Check the bucket before retrying."
        ) from exc


def supports_small_batches(binary):
    # Older readers share the version string but reject --batch-small on every read.
    if not binary:
        return False
    try:
        help_text = subprocess.check_output(
            [binary, "--help"],
            env={},
            stdin=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=3,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return any(
        line.lstrip().startswith(b"serve ") and b"--batch-small" in line
        for line in help_text.splitlines()
    )


@contextlib.contextmanager
def workspace(home, config, store, stopping):
    import local

    from reference.driftfs.repo import Repo
    from scripts import astra_gateway

    identity = binding(config)
    prepare(home, identity)
    lock = os.open(home, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise UserError("This R2 workspace is already open on this Mac.") from exc
        connected = profile(home, identity)
        if connected and config["initialize"]:
            raise UserError(
                "This R2 workspace was already connected. Reconnect without creating it."
            )
        # Staging performs startup cleanup. Do not touch its upload ledger on
        # a transient network failure, expired token or missing branch head.
        check_workspace(Repo(store), config["initialize"], stopping)
        if not connected:
            mark(home, identity + b"ready\n")
        args = astra_gateway.options(
            [
                *local.engine_options(),
                "--store",
                store,
                "--auth-file",
                str(home / "access/clients.json"),
                "--state",
                str(home / "state"),
                "--port",
                "0",
            ]
        )
        args.batch_small = supports_small_batches(args.bin)
        # Start the relay after the SDK has built the single scoped store. Close
        # the native readers before the relay to allow their final acknowledgments.
        with contextlib.ExitStack() as relay, astra_gateway.serve(args) as server:
            if args.bin:
                import r2_native

                relay.enter_context(r2_native.transport(server.origin.repo.io.store))
                server.origin.engine.stream_reads = True
            with local.publish_port(home / "access", server):
                yield server
    finally:
        os.close(lock)


def private_roots(home):
    # When launched by the desktop, protect other profiles and local journals
    # too. A standalone test or custom home has no implied sibling directories.
    yield ROOT
    yield home
    if home.parent.parts[-4:] == ("Library", "Application Support", "Astra FS", "R2"):
        yield home.parents[1]
        yield home.parents[4] / ".astra-fs"


def folder(home, config, store, request, stopping):
    import local
    from reference.driftfs.repo import Repo
    from scripts import astra_folder

    if config["initialize"] or not profile(home, binding(config)):
        raise UserError("Connect to the existing R2 workspace before using folder tools.")
    # An independent client can publish by conditional ref update without
    # opening or modifying the running gateway's private staging database.
    repo = Repo(store)
    check_workspace(repo, False, stopping)
    try:
        with contextlib.ExitStack() as helpers:
            native = None
            if request.get("action") in ("import", "verify"):
                engine = local.engine_options()
                if engine[0] == "--bin":
                    import r2_native

                    helpers.enter_context(r2_native.transport(repo.io.store))
                    native = Path(engine[1])
            return astra_folder.run(
                repo,
                request,
                progress=lambda value: send({"progress": value}),
                private_roots=tuple(private_roots(home)),
                cancelled=stopping.is_set,
                native=native,
            )
    except astra_folder.FolderError as exc:
        raise UserError(str(exc)) from exc


def safe_message(exc):
    if isinstance(exc, UserError):
        return str(exc)
    response = getattr(exc, "response", None)
    if isinstance(response, dict):
        error, metadata = response.get("Error"), response.get("ResponseMetadata")
        code = error.get("Code") if isinstance(error, dict) else None
        status = metadata.get("HTTPStatusCode") if isinstance(metadata, dict) else None
        if code == "NoSuchBucket":
            return "R2 could not find the bucket. Check the account, jurisdiction and bucket name."
        if code in ("ExpiredToken", "InvalidToken", "ExpiredTokenException"):
            return "The R2 session has expired or is invalid. Renew the credentials and reconnect."
        if status in (401, 403) or code in (
            "InvalidAccessKeyId",
            "SignatureDoesNotMatch",
            "AccessDenied",
        ):
            return "R2 denied access. Check the S3 keys and bucket Read & Write permissions."
        if status == 429 or (isinstance(status, int) and status >= 500):
            return "R2 is temporarily unavailable. Reconnect before retrying any changes."
    if type(exc).__name__ == "Conflict":
        return "Another writer changed this workspace. Refresh the branch before trying again."
    if type(exc).__module__.startswith("botocore."):
        return "Could not reach R2. Check your connection and R2 settings, then reconnect."
    return (
        "Could not open the R2 workspace. Check the profile, its permissions and your R2 settings."
    )


def main():
    os.umask(0o077)
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(ROOT))
    announced = False
    try:
        with (
            open(os.devnull, "w") as sink,
            contextlib.redirect_stdout(sink),
            contextlib.redirect_stderr(sink),
        ):
            if sys.version_info < (3, 10):  # noqa: UP036 - Macs can still have a system Python 3.9.
                raise UserError("Python 3.10 or later is required.")
            options = sys.argv[3:]
            if (
                len(sys.argv) < 3
                or sys.argv[1] != "--home"
                or options not in ([], ["--folder"], ["--report-reads"])
            ):
                raise UserError("Expected --home and an R2 profile directory.")
            home = Path(sys.argv[2])
            if not home.is_absolute() or home.resolve().is_relative_to(ROOT):
                raise UserError("Use a private R2 profile directory outside the app.")
            config = validate(receive(16 << 10))
            request = receive(64 << 10) if options == ["--folder"] else None
            stopping = threading.Event()
            for sig in (signal.SIGINT, signal.SIGTERM):
                signal.signal(sig, lambda *_: stopping.set())
            from r2_meter import R2Meter

            meter = R2Meter(config["prefix"]) if request is None else None
            configure_sdk(config, meter)
            store = f"s3://{config['bucket']}/{config['prefix']}"
            if request is not None:
                send({"result": folder(home, config, store, request, stopping)})
                return 0
            import local

            with workspace(home, config, store, stopping) as server:
                if not stopping.is_set():
                    cache = server.origin.repo.cache
                    if server.origin.engine:
                        server.origin.engine.on_frame_hit = meter.frame_hit
                    server.storage_meter = lambda: {
                        "engine": "blood" if server.origin.engine else "reference",
                        "r2": meter.snapshot(cache.hits),
                    }
                    report = meter.reporter(1, cache) if options == ["--report-reads"] else None
                    announced = True
                    local.serve(server, stopping, report=report)
            return 0
    except Exception as exc:  # noqa: BLE001 - Never send raw cloud errors or inputs to the app.
        if not announced:
            with contextlib.suppress(BrokenPipeError):
                send({"error": safe_message(exc)})
        return 1


if __name__ == "__main__":
    sys.exit(main())
