#!/bin/bash
# Copy only the gateway's required Python modules into the app's staging area.
set -euo pipefail
set -C
if [[ $# -lt 1 || $# -gt 2 || -z "$1" || ( $# -eq 2 && "$2" != --with-r2 ) ]]; then
    echo 'Usage: mac/Local/package.sh DEST [--with-r2]' >&2
    exit 2
fi
dest="$1"
while [[ "$dest" == */ && "$dest" != / ]]; do dest="${dest%/}"; done
[[ "$dest" == /* ]] || dest="$PWD/$dest"
[[ ! -L "$dest" ]] || { echo 'Workspace destination is a symlink' >&2; exit 1; }
mkdir -p "$dest"
shopt -s dotglob nullglob
contents=("$dest"/*)
((${#contents[@]} == 0)) || { echo 'Workspace destination must be empty' >&2; exit 1; }
cd "$(dirname "$0")/../.."
sources=(
    mac/Local/{local,offline}.py
    scripts/{astra,astra_auth,astra_folder,astra_gateway,astra_sync,astra_video}.py
    bridges/mount.py
    bridges/cloud/{__init__,http,origin,staging}.py
    reference/driftfs/{__init__,cache,chunk,journal,layout,mount,repo,snapshot,store}.py
    store/s3_bridge.py
)
if [[ "${2:-}" == --with-r2 ]]; then
    sources+=(mac/Local/{r2,r2_meter,r2_native,r2_worker}.py)
fi
for source in "${sources[@]}"; do
    [[ -f "$source" && ! -L "$source" ]] || { echo 'Expected a regular module' >&2; exit 1; }
    target="$dest/${source#mac/Local/}"
    mkdir -p "$(dirname "$target")"
    cat "$source" > "$target"
done
# Pin imports to these local packages, even if a host Python has a package
# with the same top-level name. Copying bytes also avoids source xattrs.
for module in scripts bridges reference store; do
    : > "$dest/$module/__init__.py"
done
if [[ "${2:-}" == --with-r2 ]]; then
    # Build time only. A pre-fetched wheel directory also supports fully offline builds.
    flags=(--isolated --disable-pip-version-check --no-input)
    if [[ -n "${ASTRA_R2_WHEELS:-}" ]]; then
        [[ -d "$ASTRA_R2_WHEELS" ]] || { echo 'Missing ASTRA_R2_WHEELS directory' >&2; exit 1; }
        flags+=(--no-index --find-links "$ASTRA_R2_WHEELS")
    fi
    python3 -IB -m pip install "${flags[@]}" --no-compile --only-binary=:all: --require-hashes \
        --target "$dest/SDK" -r mac/Local/r2-requirements.txt
    # Omit unrelated service models and host-specific console scripts. Keep the
    # original licenses and notices in each distribution's .dist-info directory.
    python3 -ISB - "$dest/SDK" <<'PY'
import shutil
import sys
from pathlib import Path

sdk = Path(sys.argv[1])
if (sdk / "bin").exists():
    shutil.rmtree(sdk / "bin")
for service in (sdk / "botocore/data").iterdir():
    if service.is_dir() and service.name != "s3":
        shutil.rmtree(service)
for record in sdk.glob("*.dist-info"):
    if not list(record.rglob("LICENSE*")) or "Root-Is-Purelib: true" not in (record / "WHEEL").read_text():
        raise SystemExit(f"Missing license or non-portable wheel: {record.name}")
sys.path.insert(0, str(sdk))
import boto3
import botocore.session

model = botocore.session.Session().get_service_model("s3").operation_model("PutObject")
if not {"IfMatch", "IfNoneMatch"} <= model.input_shape.members.keys():
    raise SystemExit("The bundled S3 SDK must support conditional writes")
PY
fi
