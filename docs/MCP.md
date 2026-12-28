# Give an agent one Astra FS branch

The optional [Model Context Protocol server](https://github.com/modelcontextprotocol/python-sdk) runs over standard input and output. A trusted launcher chooses the native executable, store and branch. By default the agent can inspect that branch. Add `--writable` to let the agent publish ordered batches on it. Review and merge from a separate trusted session.

## Install and configure

Build `drift` following the [project README](../README.md). Use Python 3.11 or newer for the MCP adapter. Run from the checkout root.

```sh
python3 -m venv .venv-mcp
.venv-mcp/bin/python -m pip install -r bridges/requirements-mcp.txt
.venv-mcp/bin/python tests/test_mcp.py
```

The test starts real stdio sessions against generated local data. It needs neither FUSE nor credentials. For an S3 store also install `boto3>=1.36,<2` in this environment and pass scoped credentials to the server through the launcher's secret manager. The server uses the checkout's S3 bridge.

For a host that accepts an `mcpServers` object, replace the example paths with absolute paths to the trusted checkout and existing store.

```json
{
  "mcpServers": {
    "astra": {
      "command": "/opt/astra-fs/.venv-mcp/bin/python",
      "args": [
        "/opt/astra-fs/bridges/agent_mcp.py",
        "--bin", "/opt/astra-fs/drift",
        "--store", "/srv/astra/objects",
        "--branch", "main"
      ]
    }
  }
}
```

For a writable task, use a dedicated branch such as `agent-42` and add `--writable`. Create it beforehand with `drift fork main agent-42` against the same store, or add `--fork-from main` to the first launch. The latter requires write access and refuses an existing destination. Remove `--fork-from` on reconnect.

## Tool contract

Start with `astra_head`. The server pins the startup commit. An external write changes `head` while default reads still see `pinned`. A successful batch or explicit refresh moves the pin. Read tools accept a full commit ID in `revision` only when the session observed it on this branch. The server remembers up to 64 distinct IDs plus the current pin.

| Tool | Inputs and results |
| --- | --- |
| `astra_head` | Returns `branch`, `head`, `pinned` and `writable`. Pass `refresh: true` to pin the current head. |
| `astra_list` | Lists immediate children under `path` (default `""` for root). Each row includes path, kind and size. |
| `astra_stat` | Inspects one `path`. Returns metadata including mode and nanosecond mtime. Omits physical chunk locators. |
| `astra_read` | Reads a file by `path`, byte `offset` and `length` (default 8 KiB, maximum 64 KiB). Returns `data`, `encoding`, `next_offset` and `eof`. Request `base64` for binary data. Default `utf8` falls back to base64 for any invalid UTF-8 slice. |
| `astra_diff` | Compares `base` with `revision` (default pin). Each changed path has an operation of A, D or M. |
| `astra_apply` | Available only with `--writable`. Publishes one commit using `expected_base`, `ops` and an optional `message`. Returns `revision` and `parent`. |

For list and diff, use `limit` from 1 to 128. Continue with the returned `revision` and pass `next_after` as `after` until it is null. Each page budgets 64 KiB for entries. The native command still scans the metadata for each page. Stat caps the underlying locator record at 2 MiB. Each native command has a 60-second deadline.

## Example batch

Replace the placeholder with the pinned commit from `astra_head` and send these arguments to `astra_apply`.

```json
{
  "expected_base": "<64 lowercase hex digits>",
  "message": "Add a test fixture",
  "ops": [
    {"op": "mkdir", "path": "fixture"},
    {"op": "create", "path": "fixture/status", "text": "ready\n"},
    {"op": "create", "path": "fixture/bytes", "base64": "AP8="}
  ]
}
```

The [native operations](APPLY.md) apply in order. File operations take exactly one of `text` or `base64`. The server generates local filenames inside a private temporary directory and rejects `source`. Each request supports up to 64 operations, 256 KiB of total decoded payloads and a 512-character commit message. Paths and link targets must be relative with no dot, parent or empty components. Their UTF-8 limits are 255 bytes per component and 4,095 bytes total.

Results appear as structured content and JSON text. Errors set the MCP error flag and return `ok: false`. A `conflict` includes `expected_base`, the current `head` when available, and the unchanged `pinned` ID. Inspect the changes with `astra_diff` and reconcile them before publishing again. On `apply_failed_check_head`, a transport interruption could have hidden a successful publication. Inspect the branch before retrying.

## Scope

Tools cannot choose a store, access arbitrary host paths, select a different branch, run shell commands or merge proposals. CLI diagnostics stay out of tool results. The server can return all file contents on the configured branch, including hidden files. Use a clean export and treat workspace bytes as untrusted input. Anyone with direct store access retains the store's permissions across branches. Use separate stores and scoped credentials when agents require isolation.
