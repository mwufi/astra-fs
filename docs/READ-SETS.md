# Check a task’s declared inputs

A worker can change `client` after reading `include/api.h`. If another worker updates the header, the two edits touch different files and can merge cleanly. A coordinator can use [read_set.py](../scripts/read_set.py) to flag the changed assumption before approving the combined tree.

Run from the repository root on Linux with Python 3.10+ and the 0.4 CLI. The script uses the standard library. This example creates a disposable directory store and a proposal that adds a previously absent header.

```sh
set -eu
work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT
export DRIFT_STORE="$work/store"
mkdir -p "$work/src/include"
printf 'v1\n' > "$work/src/include/api.h"
base=$(./drift push "$work/src")
python3 scripts/read_set.py record "$base" \
    --read include/api.h --read include/local.h --list include > "$work/reads.json"

./drift fork "$base" review
printf 'override\n' > "$work/header"
printf '%s\n' '{"v":1,"ops":[{"op":"create","path":"include/local.h","source":"header"}]}' > "$work/plan"
target=$(./drift apply "$work/plan" -b review --base "$base")
if python3 scripts/read_set.py check "$base" "$target" "$work/reads.json"; then
    echo "Expected a stale read" >&2
    exit 1
else
    test "$?" = 3
fi
test "$(./drift head main)" = "$base"
```

The report lists two changes. The missing input became present (`created`) and the names in `include` changed (`listing`). For another store or binary, put `--store URI` and `--bin PATH` before the subcommand. Both revisions must be full lowercase commit IDs.

## What is compared

- `--read PATH` records a regular file’s mode, size and a SHA-256 fingerprint of ordered chunk IDs and lengths. The fingerprint ignores timestamps and pack placement. A missing final name under an existing directory records a negative lookup. A missing or replaced parent on the target invalidates that lookup.
- `--list DIR` records a fingerprint and count of the immediate child names of an existing directory. Use `--list ''` for the root. Child contents, types, permissions and deeper descendants require separate declarations. Listing changes include added and removed counts and up to five sorted examples of each.
- No lookup follows symlinks. Recording a link, a path through a link, or a file as a directory fails. Replacing an observed file or directory with a link makes the check stale.

The version 1 record goes to stdout. Keep it in a trusted location outside worker control. `check` recomputes it at the specified base and compares the declared inputs at the target. It checks the recorded facts. Only the operator can establish whether the declarations cover everything a task read. There is no automatic tracing or signature.

| Exit | Meaning | Coordinator action |
| --- | --- | --- |
| 0 | JSON status `clean` on check | Continue review and run the combined tests on this exact target. |
| 3 | JSON status `stale` with a `changes` array | Revisit the task, rebuild or retest against the new inputs. |
| 1 | JSON error on stderr, including unavailable metadata, invalid evidence or limits | Stop review and resolve the error. |
| 2 | Invalid CLI syntax | Correct the invocation. |

The tool never moves a ref or promotes a snapshot. It compares the supplied trees without checking ancestry. Even the worker’s own edits invalidate a matching read. Run each task’s check against the exact staged commit and keep [combined tests and conditional promotion](REVIEW.md) as separate steps.

## Cost and limits

`record` reads one full native `index`. `check` reads both full indexes sequentially, bypassing the disk cache so origin metadata failures surface. This requires the descriptor and every metadata page. It reads no payload packs. Use `./drift verify ID --history` separately for retained data integrity.

Declare 1–128 unique operations with relative UTF-8 names up to 4,095 bytes and components up to 255 bytes. Records must fit in 256 KiB and be regular files. Each index has a 16 MiB encoded output limit and a 120-second timeout. Native indexing still materializes a complete tree, and decoded memory can exceed the encoded limit.

Run `python3 tests/read_set.py ./drift` for the incompatible-client example, listing and missing-name changes, and origin failure cases.
