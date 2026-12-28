"""Read-only ExecStartPre check for the fixed Astra FS systemd layout."""

import os
import platform
import re
import stat
import subprocess
import sys
from pathlib import Path

LOCAL = "/var/lib/astra/store"
BRIDGE = "/opt/astra/store/s3_bridge.py"
S3_PATH = "/opt/astra/venv/bin:/usr/bin:/bin"
APP = "opt/astra"
MODULES = (
    "scripts/astra_gateway.py",
    "scripts/astra_auth.py",
    "bridges/mount.py",
    "bridges/cloud/__init__.py",
    "bridges/cloud/http.py",
    "bridges/cloud/origin.py",
    "bridges/cloud/staging.py",
    "reference/driftfs/__init__.py",
    "reference/driftfs/store.py",
    "store/s3_bridge.py",
    "deploy/gateway/preflight.py",
)


def check_store(store):
    if store == LOCAL:
        return
    if not re.fullmatch(
        r"s3://[a-z0-9][a-z0-9-]{1,61}[a-z0-9](/[A-Za-z0-9_-][A-Za-z0-9._-]*)+", store
    ):
        raise ValueError("expected the local store or a dedicated S3 bucket and prefix")
    if store.startswith("s3://astra-example-bucket/"):
        raise ValueError("replace the example S3 bucket before starting")


def check_layout(root, store, uid, gid, owner=0):
    """Check ancestors before inspecting files. No writes or symlink traversal."""

    def protected(relative, directory=False):
        path = root / relative
        for item in reversed(path.relative_to(root).parents):
            info = (root / item).lstat()
            if not stat.S_ISDIR(info.st_mode) or info.st_uid != owner or info.st_mode & 0o022:
                raise ValueError(f"untrusted parent of /{relative}")
        info = path.lstat()
        kind = stat.S_ISDIR if directory else stat.S_ISREG
        if not kind(info.st_mode) or info.st_uid != owner or info.st_mode & 0o022:
            raise ValueError(f"expected protected /{relative}")
        return path

    def private(relative):
        path = root / relative
        protected(path.parent.relative_to(root), directory=True)
        info = path.lstat()
        mode = stat.S_IMODE(info.st_mode)
        if (info.st_uid, info.st_gid) != (uid, gid):
            raise ValueError(f"wrong service owner for /{relative}")
        if not stat.S_ISDIR(info.st_mode) or mode != 0o700:
            raise ValueError(f"expected private 0700 directory /{relative}")
        return path

    for module in MODULES:
        protected(f"{APP}/{module}")
    binary = protected(f"{APP}/drift")
    with binary.open("rb") as stream:
        header = stream.read(20)
    if (
        header[:6] != b"\x7fELF\x02\x01"
        or header[18:20] != b"\x3e\x00"
        or not os.access(binary, os.X_OK)
    ):
        raise ValueError("expected executable Linux amd64 drift")
    directory = protected("etc/astra", directory=True)
    info = directory.lstat()
    if info.st_gid != gid or stat.S_IMODE(info.st_mode) != 0o750:
        raise ValueError("expected root-controlled 0750 /etc/astra with gateway group")
    auth = directory / "clients.json"
    info = auth.lstat()
    if not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o400:
        raise ValueError("expected a read-only 0400 copy of clients.json")
    # Reuse the gateway's schema, owner, link and size checks. Suppress grant details.
    result = subprocess.run(
        [
            sys.executable,
            "-I",
            "-B",
            root / APP / "scripts/astra_auth.py",
            "list",
            "--auth-file",
            auth,
        ],
        check=False,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=10,
    )
    if result.returncode:
        raise ValueError("check clients.json format, ownership and mode 0400")
    state = private("var/lib/astra/state")
    if store == LOCAL:
        objects = private(LOCAL.lstrip("/"))
        if objects.samefile(state):
            raise ValueError("store and state must be separate")
    else:
        protected(f"{APP}/venv/bin", directory=True)


def check_sdk():
    if (
        os.getenv("DRIFT_S3_BRIDGE") != BRIDGE
        or os.getenv("PATH") != S3_PATH
        or not os.getenv("AWS_DEFAULT_REGION")
    ):
        raise ValueError("check the S3 bridge, worker PATH and region in the drop-in")
    # Read only the installed SDK model. Do not resolve credentials or make requests.
    try:
        import boto3
        from botocore.session import Session
    except ImportError:
        raise ValueError("missing S3 SDK") from None
    op = Session().get_service_model("s3").operation_model("PutObject")
    if not boto3.__version__ or not {"IfMatch", "IfNoneMatch"} <= op.input_shape.members.keys():
        raise ValueError("install boto3 with conditional S3 PutObject support")


def main():
    if sys.version_info < (3, 11) or sys.platform != "linux" or platform.machine() != "x86_64":
        raise ValueError("requires Python 3.11+ on Linux amd64")
    if not os.geteuid() or not os.getegid():
        raise ValueError("run as the unprivileged gateway account")
    if len(sys.argv) != 2:
        raise ValueError("expected one store location")
    store = sys.argv[1]
    check_store(store)
    check_layout(Path("/"), store, os.geteuid(), os.getegid())
    if store != LOCAL:
        check_sdk()


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError, subprocess.TimeoutExpired) as exc:
        sys.exit(f"Astra startup check failed. {exc}")
