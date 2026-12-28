# Coordinate multiple agents

A branch is a proposal. A commit ID pins the exact bytes a reviewer can approve. Each publication compares the destination ref with its expected base. Use a private, trusted store and run potentially untrusted project code in a separate sandbox without storage credentials.

## Publish two changes

Run this from the checkout root with a built Linux binary. The example creates a fresh store and a separate backup. The generated files contain no credentials.

```sh
set -eu
d="$PWD/drift"
work=$(mktemp -d)
export DRIFT_STORE="$work/store"
mkdir "$work/src" "$work/api" "$work/docs"
printf 'v1\n' > "$work/src/version"
base=$("$d" push "$work/src" -m "initial")
"$d" fork "$base" api
"$d" fork "$base" docs
printf 'v2\n' > "$work/api/value"
printf 'API v2\n' > "$work/docs/page"
cat > "$work/api/ops.json" <<'JSON'
{"v":1,"ops":[{"op":"replace","path":"version","source":"value"}]}
JSON
cat > "$work/docs/ops.json" <<'JSON'
{"v":1,"ops":[{"op":"mkdir","path":"guide"},{"op":"create","path":"guide/api","source":"page"}]}
JSON
api=$("$d" apply "$work/api/ops.json" -b api --base "$base" -m "update version")
docs=$("$d" apply "$work/docs/ops.json" -b docs --base "$base" -m "publish guide")
"$d" branches
"$d" diff "$base" "$api" --json
"$d" diff "$base" "$docs" --json
"$d" summary "$docs"
```

Both agents can work concurrently. The coordinator reviews a pinned result. This example merges only the two generated proposals. Stage the proposals on a review branch and test the combined result before making it visible on main. The [incompatible client and server example](REVIEW.md) shows why individual tests can miss a failure.

```sh
cat > "$work/review.json" <<JSON
{"v":1,"proposals":[
  {"id":"$api","paths":["version"]},
  {"id":"$docs","paths":["guide"]}
]}
JSON
"$d" fork "$base" review
"$d" integrate "$work/review.json" --base "$base" -b review --dry-run
tip=$("$d" integrate "$work/review.json" --base "$base" -b review)
"$d" checkout "$tip" "$work/test"
cmp "$work/test/version" "$work/api/value"
cmp "$work/test/guide/api" "$work/docs/page"
test "$("$d" head main)" = "$base"
"$d" promote "$tip" --base "$base" --dry-run
"$d" promote "$tip" --base "$base"
test "$("$d" head main)" = "$tip"
"$d" changes main --since "$base"
"$d" log main -n 2 --json
"$d" verify "$tip" --history
"$d" mirror "$tip" "$work/backup" -b release
"$d" --store "$work/backup" checkout release "$work/restored"
cmp "$work/restored/version" "$work/api/value"
cmp "$work/restored/guide/api" "$work/docs/page"
"$d" audit --inventory
printf 'Store, inputs and verified backup in %s\n' "$work"
```

To give an agent file tools over standard input and output, use the optional [MCP adapter](MCP.md). For shell and editor workloads use a [pinned mount](STREAM.md) with a dedicated branch and [recoverable spool](RECOVERY.md).

## Integrate a group in one publication

Use `integrate PLAN --base ID [-b BRANCH]` when all proposals start at the same commit. The plan is a regular file of at most 1 MiB. Its version is 1. Supply between 1 and 128 distinct, full proposal IDs. Each proposal must have exactly one parent equal to the base. Each `paths` list must contain 1 to 128 nonempty, relative paths. Generate the plan in a directory controlled by the reviewer. A mutable plan under a worker's control could change between preview and publication.

Each allowed path covers the named entry and its descendants. A grant for `code` excludes `codegen`. A rename must keep both source and target in scope. New or changed symlinks require their containing directory to be covered as well. This prevents a grant root from becoming a link to an unapproved sibling. Grants apply to the complete logical change, including deletions, mode changes and symlink targets. These checks constrain paths touched in a merge. They provide no storage credentials or process isolation. Test the result in a sandbox before running it with privileges.

Preview returns `status`, `base`, the proposal count and the net changes on success. A conflict reports the failing `incoming` ID when known. The exit code is 3 for a stale destination, a wrong parent, an out-of-scope change or a conflicting proposal. Malformed input exits 1. Both preview and publication read the affected packs from the origin and verify the new or modified files, including their frame hashes. Existing, unchanged files can be checked separately with `verify`. The real command repeats validation and builds a sequence of two-parent merges in plan order. Each worker commit remains reachable and each merge appears in `log` and `changes`. Only the last ID goes to the branch in one conditional update. No reader following the branch sees a partially accepted group. Failed attempts can leave unreachable immutable objects.

For a proposal based on older history, use `merge REV --base ID --allow-path PATH`. Repeat the path flag for multiple grants and pass the same flags for preview and publication. Any change outside the allowed paths rejects the whole proposal with status `outside-scope`. Omitting the flag permits all paths. Use the reviewed commit ID for `REV`.

Run `python3 scripts/agents_demo.py ./drift --agents 64` to compare independent integrations against a single reviewed batch. Eight parallel workers create sparse workspaces and race for the destination. The example checks acknowledged commits and resumable change pages, compares the two trees, verifies history, and compiles and runs the generated C project.

## Publish an exact tested ID

`promote ID --base BASE [-b BRANCH] [--dry-run]` moves an existing branch to the named immutable candidate. A branch name in place of the candidate is invalid. The old head must equal BASE and appear strictly earlier on the candidate’s first-parent chain. This preserves the meaning of outstanding `changes` cursors. A moved staging branch cannot change the approved bytes. Only a single conditional 64-byte branch write is needed.

A preview returns JSON with `base`, `candidate`, `status` and `verified_commits` on success. The actual command repeats the checks and prints the approved ID. Stale heads, unchanged candidates and incompatible ancestry return status 3. A promotion with an uncertain acknowledgement reports its candidate. Resolve the branch and inspect its first-parent history before deciding whether it still needs to be promoted.

The origin must provide the base descriptor and the newly traversed candidate snapshots, including second parents, until traversal reaches the base. The base payload and earlier history are assumed to be retained. A full `verify ID --history` is the stronger check. Promotion has no policy engine. Only a trusted reviewer should have write access to the destination. Keep the tested ID and its evidence outside the worker’s workspace.

Run `python3 scripts/exploration_fixture.py ./drift --compare` for 25 rounds of four alternatives. It checks rejected alternatives, compares the approved history in two stores and restores it offline.

## Decide whether to publish

| Command | Contract |
| --- | --- |
| `branches` | Sorted JSON array of branch names. S3 requires permission to list the refs prefix. Resolve the selected head separately. |
| `summary REV` | ID, parents, commit message, nanosecond timestamp, counts and sizes from verified metadata. Directories include the root. Logical bytes count every file. Chunk and pack bytes count distinct digests. Pack bytes can include unrelated data. |
| `log REV --json -n N` | First-parent order, newest first. Each record includes all parents. Nanosecond timestamps can exceed JavaScript's exact integer range. Use IDs for ordering and identity. |
| `diff A B --json` | A sorted array of `op` and `path` objects. A, D and M mean added, deleted and modified. An empty path names the root. Renames appear as removed and added paths. |
| `merge REV --base ID --dry-run` | Reports `base`, `incoming`, `ancestor`, `status` and sorted `conflicts`. No objects or refs are written. Clean and already-merged plans exit 0. Conflicting paths, stale heads, unrelated histories and ambiguous ancestry exit 3. Other failures exit 1 and might produce no JSON. |
| `apply FILE --base ID -b BRANCH` | Publishes a [versioned manifest](APPLY.md) once. Rebuild a stale proposal against a fresh pin after reviewing the competing edit. |

A preview holds no lock. Use its exact `incoming` commit when merging and keep the reviewed `base`. A later update of the source branch cannot silently expand the approved change. The coordinator should rerun review after any destination conflict. Path equality compares type, mode, content and link targets. Timestamp-only edits do not produce conflicts. There is no automatic text merge.

## Resume after disconnection

`changes REV --since ID [-n N]` uses the previous acknowledged head as a cursor. It returns commits in chronological order along the first-parent chain, including intermediate merges in a batch. The default page size is 20. Save `cursor` only after processing the page. While `has_more` is true, request the next page against the returned `tip` with `--since` set to the latest cursor. Then poll the branch for further updates.

The `changes` array is the net tree diff over that page. A change and its revert can cancel out while both commits remain in the list. A second merge parent is visible through the corresponding merge commit. An unknown first-parent cursor returns conflict code 3. Reconcile the new head explicitly. Reads are polling-based and scan history back to the cursor. The change feed does not invalidate an already mounted view.

## Retain and audit history

- `verify REV` checks one snapshot from the origin. Add `--history` to visit both parents of every reachable commit. Pack bytes checked can include the same pack in different snapshots.
- `mirror REV DEST [-b NAME] [--base DEST_ID]` copies immutable bytes with their original IDs to a separate directory or S3 prefix. Creation requires an absent destination branch. Updating requires its exact old ID and a fast-forward. Both S3 endpoints, if used, share the SDK configuration. The operation reads the complete source history and checks existing destination objects for byte equality. Interrupted transfers can leave staged objects. Re-read the destination head after an ambiguous response. Check the backup independently using `--store DEST verify NAME --history`.
- `audit` verifies all listed branches and optional repeated `--pin ID` roots. Add `--inventory` to count recognized commit, page and pack objects outside that set. It reads the origin, bypasses disk cache, checks for changed heads at the end and performs no writes. S3 enumeration is limited to 100,000 returned IDs per object class and 100,000 branch names. The report omits noncanonical keys.
- **Unreferenced counts are advisory.** Active writers, detached work, recoverable spools and pinned readers may still need these objects. Supply known pins, keep backups and avoid deleting based on this report. Safe remote reclamation requires a retention policy and coordination with writers.
