#!/bin/sh
# Run explicitly from a trusted checkout with a prebuilt native engine.
# DRIFT_BIN=/path/to/drift [DRIFT_TEST_MOTO=1] sh scripts/check-working-folder.sh
# Linux and macOS. Uses disposable homes and loopback only. No mounts or installs.
set -eu
umask 077

fail() {
    printf 'check-working-folder: %s\n' "$1" >&2
    exit 1
}

[ "$#" -eq 0 ] || fail 'expected no arguments, set DRIFT_BIN and optionally DRIFT_TEST_MOTO=1'
[ "$(id -u)" -ne 0 ] || fail 'run as an ordinary user'
platform=$(uname -s)
case "$platform" in Darwin|Linux) ;; *) fail 'requires macOS or Linux' ;; esac
moto=${DRIFT_TEST_MOTO:-0}
case "$moto" in 0|1) ;; *) fail 'DRIFT_TEST_MOTO must be 0 or 1' ;; esac
root=$(CDPATH= cd "$(dirname "$0")/.." && pwd -P)
binary=${DRIFT_BIN:-"$root/drift"}
case "$binary" in /*) ;; *) binary="$PWD/$binary" ;; esac
[ -f "$binary" ] && [ -x "$binary" ] || fail 'set DRIFT_BIN to an executable native drift build'
python=$(command -v python3) || fail 'need Python 3.10+ with SQLite'
case "$python" in /*) ;; *) python="$PWD/$python" ;; esac
path="$(dirname "$python"):/usr/bin:/bin:/usr/sbin:/sbin"
cd "$root"
work=$(mktemp -d "${TMPDIR:-/tmp}/astra-working.XXXXXXXX")
trap 'rm -rf -- "$work"' EXIT
trap 'exit 1' HUP INT TERM
work=$(cd "$work" && pwd -P)
mkdir "$work/home" "$work/tmp"

clean() {
    env -i PATH="$path" HOME="$work/home" CFFIXED_USER_HOME="$work/home" TMPDIR="$work/tmp" \
        CLANG_MODULE_CACHE_PATH="$work/modules" SWIFT_MODULE_CACHE_PATH="$work/modules" \
        NO_PROXY=127.0.0.1,localhost AWS_EC2_METADATA_DISABLED=true AWS_CONFIG_FILE=/dev/null \
        AWS_SHARED_CREDENTIALS_FILE=/dev/null BOTO_CONFIG=/dev/null PIP_NO_INDEX=1 \
        DRIFT_BIN="$binary" DRIFT_TEST_MOTO="$moto" "$@"
}

clean "$python" -IB -c 'import sqlite3, sys; sys.exit(sys.version_info < (3, 10))' ||
    fail 'need Python 3.10+ with SQLite'
clean "$binary" --version || fail 'cannot run DRIFT_BIN --version'
clean "$binary" --help > "$work/help" || fail 'cannot run DRIFT_BIN --help'
grep -Eq '^[[:space:]]*serve .*--batch-small' "$work/help" ||
    fail 'DRIFT_BIN must support native serve --batch-small'
if [ "$moto" = 1 ]; then
    clean "$python" -IB -c 'import boto3; from moto import mock_aws; from moto.server import MotoRequestHandler, create_backend_app' ||
        fail 'DRIFT_TEST_MOTO=1 needs boto3 and moto[server] in the active Python environment'
fi
if [ "$platform" = Darwin ]; then
    case "$work" in /private/*) ;; *) fail 'set TMPDIR to a local APFS directory under /private' ;; esac
    clean xcode-select -p >/dev/null || fail 'need installed Xcode Command Line Tools'
    clean xcrun --sdk macosx --find swiftc >/dev/null || fail 'need the macOS SDK and Swift compiler'
    # Companion probes these desktop Python installations independently of the active venv.
    found=0
    for candidate in /opt/homebrew/bin/python3 /usr/local/bin/python3 /Library/Frameworks/Python.framework/Versions/Current/bin/python3; do
        if [ -x "$candidate" ] && clean "$candidate" -IB -c 'import sqlite3, sys; sys.exit(sys.version_info < (3, 10))'; then
            found=1
            break
        fi
    done
    [ "$found" = 1 ] || fail 'the desktop helper needs Homebrew or python.org Python 3.10+ with SQLite'
fi

# The second argument counts intentional Darwin-only cases on Linux. Reject
# missing files, empty suites, all-skipped runs and unexpected skips.
total=0
run() {
    skipped=0
    if [ "$platform" = Linux ]; then skipped=${2:-0}; fi
    ok=OK
    if [ "$skipped" -gt 0 ]; then ok="OK (skipped=$skipped)"; fi
    printf '\n==> %s\n' "$1"
    log="$work/result"
    if ! clean "$python" -IB "$1" -v > "$log" 2>&1 || ! grep -Fxq "$ok" "$log"; then
        tail -n 80 "$log" >&2
        fail "$1 failed or did not report $ok"
    fi
    count=$(awk '/^Ran [0-9]+ tests? in / {print $2}' "$log")
    [ "${count:-0}" -gt "$skipped" ] || fail "$1 did not execute any tests"
    total=$((total + count - skipped))
    grep -E '^Ran [0-9]+ tests? in |^OK' "$log"
}

printf 'Native working-folder tests (%s, Moto=%s)\n' "$platform" "$moto"
run tests/test_reader_small.py
run tests/test_gateway_small.py
run tests/test_sync_small.py
run tests/test_sync_upload_priority.py
run tests/test_working_sparse.py
run tests/test_astra_sync.py 7
run tests/test_astra_sync_wal.py 3
run tests/test_sync_cancel.py
run tests/test_sync_receipts.py
run tests/test_sync_open_files.py 19
run tests/test_folder_recovery_paths.py
run tests/test_working_folder_scope.py
run mac/Local/test_offline_poll.py
run mac/Local/test_offline_resume.py 1
run mac/Local/test_saved_resume.py 9
run mac/Local/test_delete_review.py 12
run mac/Local/test_offline.py 2
if [ "$moto" = 1 ]; then
    run tests/test_reader_small_socket.py
else
    echo 'Optional Moto socket and R2 desktop tests disabled. Set DRIFT_TEST_MOTO=1 to include them.'
fi
if [ "$platform" = Darwin ]; then
    run tests/test_sync_exclusive.py
    run mac/Local/test_review_disconnect.py
    # The Boat fixture substitutes local shell clients for both guests.
    run tests/test_boat_working.py
    if [ "$moto" = 1 ]; then run mac/Local/test_r2_desktop.py; fi
    # The presentation harness builds its own Swift module cache.
    if [ -d "$work/modules" ]; then rm -r "$work/modules"; fi
    echo '==> Offscreen working-folder presentation checks'
    clean bash mac/Tests/check-presentation.sh "$work/screens"
    for view in work-locally working-folder sync-review sync-settings sync-paused; do
        [ -s "$work/screens/$view.png" ] || fail "missing offscreen check for $view"
    done
else
    echo 'Darwin exclusive rename, Swift desktop, local handoff and offscreen checks require macOS.'
fi
echo "Working-folder checks passed ($total Python tests executed, $platform, Moto=$moto)"
