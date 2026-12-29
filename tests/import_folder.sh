#!/usr/bin/env bash
# Local integration and timing example. Run with bash tests/import_folder.sh [file-count].
set -euo pipefail
umask 077
bin=${DRIFT_BIN:-./drift}
count=${1:-5000}
[[ $count =~ ^[1-9][0-9]*$ ]] || exit 2
# macOS commonly spells the temporary directory through a /var symlink.
scratch=$(cd "${TMPDIR:-/tmp}" && pwd -P)
work=$(mktemp -d "$scratch/astra-import.XXXXXXXX")
trap 'rm -rf -- "$work"' EXIT
unset DRIFT_CACHE DRIFT_CACHE_BYTES
export DRIFT_STORE="$work/store"
src=$work/package
mkdir -p "$work/base/apps" "$src/node_modules/.bin" "$src/node_modules/foo" "$src/lib"
printf 'preserved' > "$work/base/apps/readme"
printf '#!/bin/sh\nexit 0\n' > "$src/node_modules/foo/bin.js"
chmod 751 "$src/node_modules/foo/bin.js"
ln -s ../foo/bin.js "$src/node_modules/.bin/foo"
for ((i=1; i<=count; i++)); do
    printf 'export default %d\n' "$i" > "$src/lib/mod-$i.js"
done
base=$("$bin" push "$work/base")
"$bin" fork "$base" worker >/dev/null
printf 'Importing %s modules plus a package command\n' "$count"
time "$bin" --stats import "$src" apps/web/source --base "$base" -b worker -m 'Add web sources' > "$work/tip"
tip=$(<"$work/tip")
[[ $("$bin" head main) == "$base" && $("$bin" head worker) == "$tip" ]]
"$bin" verify "$tip" --history
"$bin" checkout "$tip" "$work/out" >/dev/null
out=$work/out/apps/web/source
cmp "$work/base/apps/readme" "$work/out/apps/readme"
[[ $(readlink "$out/node_modules/.bin/foo") == ../foo/bin.js ]]
cmd=$out/node_modules/foo/bin.js
if [[ $(uname -s) == Darwin ]]; then
    [[ $(stat -f %Lp "$cmd") == 751 ]]
else
    [[ $(stat -c %a "$cmd") == 751 ]]
fi
cmp "$src/node_modules/foo/bin.js" "$cmd"
diff -r "$src/lib" "$out/lib"

reject_import() {
    local expected=$1 status=0
    shift
    "$bin" import "$@" > "$work/stdout" 2> "$work/stderr" || status=$?
    if [[ $status != "$expected" ]]; then
        printf 'Expected status %s, got %s\n' "$expected" "$status" >&2
        cat "$work/stderr" >&2
        exit 1
    fi
}
reject_import 1 "$src" other
reject_import 3 "$src" other -b worker --base "$base"
reject_import 1 "$src" apps/web/source -b worker --base "$tip"
reject_import 1 "$src" ../outside --base "$base"
reject_import 1 "$src" apps/readme/child --base "$base"
reject_import 1 "$src" new --base "$base" --cache "$src/lib"
if [[ -d $work/PACKAGE ]]; then
    reject_import 1 "$src" new --base "$base" --cache "$work/PACKAGE/LIB"
    reject_import 1 "$src" new --base "$base" --cache "$work/PACKAGE/missing"
fi
reject_import 1 "$DRIFT_STORE" new --base "$base"
reject_import 1 "$work" new --base "$base"
reject_import 1 "$src/node_modules/foo/bin.js" new --base "$base"
ln -s "$src" "$work/alias"
reject_import 1 "$work/alias/" new --base "$base"
reject_import 1 "$work/alias/lib" new --base "$base"
mkdir "$work/special"
mkfifo "$work/special/fifo"
reject_import 1 "$work/special" new --base "$base"
printf -v part '%0255d' 0
long=$part
for ((i=1; i<16; i++)); do long+="/$part"; done
reject_import 1 "$src" "$long" --base "$base"
ln -s ../outside "$src/bad"
reject_import 1 "$src" deep/nested/new --base "$base"
[[ $("$bin" head main) == "$base" && $("$bin" head worker) == "$tip" ]]

# Exactly one contender can publish against the shared main base.
pids=()
for i in {0..3}; do
    "$bin" import "$src/node_modules/foo" "race/$i" --base "$base" \
        > "$work/tip-$i" 2> "$work/err-$i" &
    pids+=("$!")
done
winner=
for i in "${!pids[@]}"; do
    status=0
    wait "${pids[i]}" || status=$?
    if [[ $status == 0 ]]; then
        [[ -z $winner ]]
        winner=$i
    elif [[ $status != 3 ]]; then
        cat "$work/err-$i" >&2
        exit 1
    fi
done
[[ -n $winner && $("$bin" head main) == "$(<"$work/tip-$winner")" ]]
"$bin" checkout main "$work/won" >/dev/null
published=("$work/won/race/"*)
[[ ${#published[@]} == 1 && ${published[0]} == "$work/won/race/$winner" ]]
cmp "$work/won/race/$winner/bin.js" "$src/node_modules/foo/bin.js"
printf 'Import, checkout, rejection and CAS checks passed\n'
