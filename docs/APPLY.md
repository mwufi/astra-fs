# Publish a batch of agent edits

Use `drift apply` when an agent knows which paths it changed. The command starts from the exact commit in `--base`, applies the operations in order and publishes one successor. Paths outside the batch keep their previous contents and locators. No checkout or mount is required.

## Example

With a configured store and an existing `main`, choose a fresh branch and a new directory name in the workspace.

```sh
set -eu
base=$(./drift head main)
./drift fork "$base" agent-42
bundle=$(mktemp -d)
printf '%s\n' 'ready' > "$bundle/status"
cat > "$bundle/changes.json" <<'JSON'
{
  "v": 1,
  "ops": [
    {"op": "mkdir", "path": "result"},
    {"op": "create", "path": "result/state", "source": "status", "mode": 384},
    {"op": "rename", "path": "result/state", "to": "result/status"},
    {"op": "symlink", "path": "current", "target": "result/status"}
  ]
}
JSON
tip=$(./drift apply "$bundle/changes.json" --base "$base" -b agent-42 -m "Write status")
./drift diff "$base" "$tip"
./drift cat "$tip" result/status
./drift verify "$tip"
```

Each operation requires `op` and `path`. The only additional fields allowed are in this table.

| Operation | Additional fields | Effect |
| --- | --- | --- |
| `put` | `source`, optional `mode` | Create a regular file or replace an existing regular file. |
| `create` | `source`, optional `mode` | Require the destination to be absent. |
| `replace` | `source`, optional `mode` | Require an existing regular file. |
| `mkdir` | Optional `mode` | Create a new directory beneath an existing one. |
| `symlink` | `target` | Store a relative link without opening the target. Leading parent steps may climb to the workspace root. |
| `chmod` | `mode` | Change permission bits on a file or directory. |
| `rename` | `to` | Move a file, link or entire directory to an absent destination. |
| `delete` | None | Remove a file, link or empty directory. Remove children explicitly first. |

Use relative, slash-separated UTF-8 paths. The root, empty components, NUL, dot and parent components are invalid for `path`, `to` and `source`. Limit each component to 255 UTF-8 bytes and each relative path or link target to 4,095 bytes. Directory moves must leave room for every descendant. Checkout is also subject to the destination filesystem's limits on paths and symlink targets.

For a link at `result/current`, `../status` stays in the workspace. Both `../../status` and `alias/../status` fail. A named component might itself be a symlink, so no parent step is allowed after a name. Moving a link or its containing directory revalidates the target at its new location.

Workspace operations never traverse links. Modes are decimal JSON integers from 0 through 511. New files default to 420 (0644), directories to 493 (0755). Replacing a file preserves its mode unless specified. File contents and modification time come from the source.

## Inputs and failure handling

- Use a trusted, quiescent bundle directory. `source` is relative to the manifest's directory, independent of the shell's working directory. On macOS and Linux, Blood pins that directory and opens the manifest and each source component with nonblocking, no-follow `openat`. Source paths support up to 64 components. Payloads must be regular files with exactly one hard link. Keep secrets outside the bundle.
- The UTF-8 manifest is limited to 1 MiB and 1 to 4,096 operations. Unknown and duplicate fields fail. Validation of names and source metadata precedes pack uploads. Only payloads surviving the ordered batch need to be read, once per source name. The current planner holds the namespace in memory. Directory renames and empty-directory checks scan it.
- Success prints a new commit ID, even for a batch that leaves the same logical content. Only one conditional ref write can publish it. The branch defaults to `main`. A stale base or lost publication race exits with status 3. Review the competing head and rebuild the batch against it. Validation and I/O failures exit with status 1. A failed attempt may leave unreachable immutable objects. If the final response is lost, inspect the branch and candidate commit before retrying.

Run `python3 tests/test_apply.py` against a built CLI to check rollback, path restrictions, independent decoding, deduplication, merge and eight competing writers. Run `python3 tests/test_native_package_links.py` for package symlinks, moves and scoped review.
