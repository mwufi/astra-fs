# Review a sparse task with declared inputs

A worker updates a small program in a repository that also holds a large asset. Another worker changes a header. The paths merge cleanly, but the program depended on the original header. This exercise checks a transfer budget, rejects the stale combination, tests the independent fix, publishes it and restores the entire project offline.

Use the [Linux package](TEST-LAB.md#package-a-verified-linux-build) or build `./drift` from `main`. You need Python 3.11+, a C compiler and standard Linux tools. Run the [planner](CHECKOUT-PLAN.md) and [declared reads](READ-SETS.md) from the same source revision. Run the blocks in one shell. Everything lives in a fresh temporary directory.

## Pin and extract the working set

```sh
set -eu
w=$(mktemp -d)
trap 'rm -rf -- "$w"' EXIT
export DRIFT_STORE="$w/store"
unset DRIFT_CACHE DRIFT_CACHE_BYTES
mkdir -p "$w/src/include" "$w/src/app" "$w/src/assets"
printf '#define INPUT 41\n' > "$w/src/include/number.h"
printf 'int main(void) { return 1; }\n' > "$w/src/app/main.c"
dd if=/dev/zero of="$w/src/assets/scene.bin" bs=1048576 count=8 2>/dev/null
base=$(./drift push "$w/src")
plan_task() {
    python3 scripts/checkout_plan.py "$base" --only include/number.h --only app/main.c "$@"
}
plan_task
if plan_task --checkout "$w/task" --max-logical-bytes 1 --max-gets 8 --max-get-bytes 65536
then exit 1
else test "$?" = 3
fi
test ! -e "$w/task"
plan_task --checkout "$w/task" --max-logical-bytes 4096 --max-gets 8 --max-get-bytes 65536
test ! -e "$w/task/assets"
python3 scripts/read_set.py record "$base" --read include/number.h \
    --read include/optional.h --list include > "$w/reads.json"
```

Planning reads metadata before applying the checkout limits. Recording the task’s inputs reads the complete index. Both steps use the pinned ID. The worker depends on a specific header, the absence of another header and the names in the include directory.

## Reject the incompatible combination

```sh
./drift fork "$base" app
./drift fork "$base" headers
cat > "$w/task/app/main.c" <<'C'
#include "number.h"
int main(void) { return INPUT + 1 == 42 ? 0 : 1; }
C
cat > "$w/task/ops.json" <<'JSON'
{"v":1,"ops":[{"op":"replace","path":"app/main.c","source":"app/main.c"}]}
JSON
app=$(./drift apply "$w/task/ops.json" -b app --base "$base")
printf '#define INPUT 40\n' > "$w/new-header"
other=$(./drift replace include/number.h "$w/new-header" -b headers --base "$base")
cat > "$w/both.json" <<JSON
{"v":1,"proposals":[
  {"id":"$app","paths":["app"]},
  {"id":"$other","paths":["include"]}
]}
JSON
./drift fork "$base" review
combined=$(./drift integrate "$w/both.json" -b review --base "$base")
if python3 scripts/read_set.py check "$base" "$combined" "$w/reads.json"
then exit 1
else test "$?" = 3
fi
test "$(./drift head main)" = "$base"
```

The coordinator checks the declared inputs against the combined ID. This worker only edited the application. Its input header now differs. In a real review, decide whether to rebase the worker or exclude the incompatible change. Here the header change stays on its own branch.

## Test, promote and restore

```sh
python3 scripts/read_set.py check "$base" "$app" "$w/reads.json"
./drift checkout "$app" "$w/test" --only app --only include
cc -I"$w/test/include" "$w/test/app/main.c" -o "$w/answer"
"$w/answer"
./drift promote "$app" --base "$base"
test "$(./drift head main)" = "$app"
./drift mirror "$app" "$w/backup" -b accepted
mv "$DRIFT_STORE" "$w/detached"
./drift --store "$w/backup" verify accepted --history
./drift --store "$w/backup" checkout accepted "$w/restore"
cmp "$w/restore/assets/scene.bin" "$w/src/assets/scene.bin"
cmp "$w/restore/include/number.h" "$w/src/include/number.h"
cmp "$w/restore/app/main.c" "$w/task/app/main.c"
echo 'The approved program and omitted asset both survived offline restore.'
```

The read list is an explicit declaration. Its checks cannot discover undeclared dependencies, replace application tests or enforce permissions. The coordinator owns the record and decides which candidate to promote. Keep real agent-generated programs in an isolated test environment without storage credentials.
