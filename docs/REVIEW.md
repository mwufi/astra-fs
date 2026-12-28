# Test the combined workspace before publication

Two proposals can pass independently and still disagree on an interface. The engine can detect a conflicting path, a stale base or a damaged pack. It cannot infer an application contract. Stage changes and run the contract tests on the exact combined commit. The [single-store workflow](WORKFLOWS.md#publish-an-exact-tested-id) uses `promote` for this. The example below also exercises an independent release store. Only the trusted coordinator needs permission to advance the release store.

In this example the server initially speaks v1. The client accepts v1, v2 and v3. One agent upgrades the server to v2. Another removes everything except v1 from the client. Each change works against the original files. The agents edit different paths, so the filesystem preview is clean. Putting their changes together breaks the client.

## Try the failure and the fix

Run this example from the checkout or extracted Linux release, with the compiled `drift` binary at the root. It needs a POSIX shell and standard Linux utilities. It creates two disposable directory stores and uses a fixed check that treats the proposed files as data.

```sh
set -eu
d="$PWD/drift"
w=$(mktemp -d)
trap 'rm -rf -- "$w"' EXIT
unset DRIFT_CACHE DRIFT_CACHE_BYTES
release_store="$w/release"
staging_store="$w/staging"
release_cli() { "$d" --store "$release_store" "$@"; }
staging_cli() { "$d" --store "$staging_store" "$@"; }

mkdir "$w/src"
printf 'v1\n' > "$w/src/server"
printf 'v1\nv2\nv3\n' > "$w/src/client"
base=$(release_cli push "$w/src")
release_cli mirror "$base" "$staging_store"
staging_cli fork "$base" server-agent
staging_cli fork "$base" client-agent
printf 'v2\n' > "$w/server"
printf 'v1\n' > "$w/client"
server=$(staging_cli replace server "$w/server" -b server-agent --base "$base")
client=$(staging_cli replace client "$w/client" -b client-agent --base "$base")

check_contract() (
    tree="$w/test-$1"
    staging_cli verify "$1" --history >/dev/null || exit 2
    staging_cli checkout "$1" "$tree" >/dev/null || exit 2
    version=$(cat "$tree/server") || exit 2
    grep -Fxq -- "$version" "$tree/client"
)

prepare_group() (
    cat > "$w/plan" <<JSON
{"v":1,"proposals":[
  {"id":"$server","paths":["server"]},
  {"id":"$1","paths":["client"]}
]}
JSON
    staging_cli fork "$base" "$2" >/dev/null || exit 2
    staging_cli integrate "$w/plan" -b "$2" --base "$base" --dry-run >&2 || exit 2
    staging_cli integrate "$w/plan" -b "$2" --base "$base"
)

check_contract "$server"
check_contract "$client"
bad=$(prepare_group "$client" first-review)
if check_contract "$bad"; then
    echo "Expected the two proposals to be incompatible" >&2
    exit 1
else
    test "$?" = 1
fi
test "$(release_cli head main)" = "$base"
echo "Both proposals passed separately. Their combination failed. Main stayed pinned."

staging_cli fork "$base" revised-client
printf 'v1\nv2\n' > "$w/client"
fixed=$(staging_cli replace client "$w/client" -b revised-client --base "$base")
check_contract "$fixed"
approved=$(prepare_group "$fixed" second-review)
check_contract "$approved"

# A concurrent release must invalidate the original approval.
release_cli fork "$base" already-moved
advanced=$(release_cli replace server "$w/server" -b already-moved --base "$base")
if staging_cli mirror "$approved" "$release_store" -b already-moved --base "$base"; then
    echo "Expected a stale destination conflict" >&2
    exit 1
else
    test "$?" = 3
fi
test "$(release_cli head already-moved)" = "$advanced"

# Even if the staging branch moves, publish only the ID that passed.
staging_cli replace client "$w/src/client" -b second-review --base "$approved" >/dev/null
test "$(staging_cli head second-review)" != "$approved"
staging_cli promote "$approved" --base "$base" --dry-run
staging_cli promote "$approved" --base "$base"
test "$(staging_cli head main)" = "$approved"
staging_cli mirror "$approved" "$release_store" --base "$base"
test "$(release_cli head main)" = "$approved"
release_cli verify main --history
release_cli checkout main "$w/restored"
cmp "$w/restored/server" "$w/server"
cmp "$w/restored/client" "$w/client"
echo "Only the tested commit reached main. The cold restore matched both files."
```

## Use this pattern on real projects

1. Keep the release credentials with a trusted coordinator. Give agents access to their own task inputs and proposal branches. Keep the plan, test policy and approval records outside worker control.
2. Review immutable IDs and path grants. Stage the group on an isolated branch. Treat a clean preview as permission to run further checks.
3. Pass a checkout of the pinned candidate to a separate sandbox without storage credentials. Execute tests there. Record the pinned base, candidate, test version and outcome outside the checkout.
4. Promote that exact ID only after approval. The destination must still be at the expected base. If it moved, rebuild and retest against the new base. If a response was lost, inspect the destination history before retrying.

The example uses two stores because a verified `mirror` can carry the tested ID unchanged across stores. It copies and verifies the reachable history, so it can be expensive on large projects. Both stores are under the same user in the demo. Branch protection, credential separation and durable approval records require operational controls. In 0.4, use `promote` within one trusted store when no second copy is required. A mirror remains useful for an independent backup or for a destination with separate credentials.
