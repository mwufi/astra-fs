#!/bin/sh
# Run from the source directory. Build the Blood executable first.
set -eu
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
export DRIFT_STORE="$tmp/objects" DRIFT_CACHE="$tmp/cache"
DRIFT_BIN="${DRIFT_BIN:-$PWD/drift}"
if [ ! -x "$DRIFT_BIN" ]; then
    echo "Build the CLI first with blood build --release -o drift" >&2
    exit 1
fi
drift() { "$DRIFT_BIN" "$@"; }
mkdir "$tmp/src"
printf '%s\n' '#define ANSWER 41' > "$tmp/src/answer.h"
cat > "$tmp/src/main.c" <<'C'
#include <stdio.h>
#include "answer.h"
int main(void) { printf("%d\n", ANSWER); }
C
base=$(drift --stats push "$tmp/src" -m "initial import")
echo "Base $base"
drift fork main agent-1 >/dev/null
printf '%s\n' '#define ANSWER 42' > "$tmp/edit"
proposal=$(drift --stats replace answer.h "$tmp/edit" -b agent-1 --base "$base")
echo "Agent proposed $proposal"
drift diff main agent-1
drift --stats checkout agent-1 "$tmp/build" >/dev/null
if command -v cc >/dev/null; then
    cc "$tmp/build/main.c" -o "$tmp/app"
    test "$("$tmp/app")" = 42
    echo "Compiled agent result: 42"
fi
test "$(drift cat main answer.h)" = "#define ANSWER 41"
drift merge "$proposal" --base "$base" >/dev/null
test "$(drift cat main answer.h)" = "#define ANSWER 42"
drift verify "$base"
drift verify main
echo "Success. Original and merged versions verified."
