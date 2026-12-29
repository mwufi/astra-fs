# Connect an agent to a private Astra workspace

The gateway keeps the storage credential and Linux Blood executable on the server. A Mac or agent gets a separate opaque credential and uses HTTPS. The service listens on 127.0.0.1. Connect through a private SSH tunnel or a trusted local TLS proxy. Do not expose the Python HTTP listener directly on a network.

**One store is one read audience.** Every valid token can read all snapshots, including old and detached commits. A writer can publish only to its granted branch and paths. Use separate stores, processes and service credentials for different read audiences. Only the gateway and trusted administrators should have direct write access to this store. Follow the [credential guide](GATEWAY-AUTH.md) to issue, rotate and revoke access.

## Try the service on a Linux host

Run from this checkout with Python 3.10+ and a [built drift binary](../README.md#build-and-run). Start with an empty, private directory. Keep store, staging, credentials, caches and client files separate. Save the printed directory for the second shell.

```sh
umask 077
work=$(mktemp -d)
printf '%s\n' "$work"
python3 scripts/astra_auth.py init --auth-file "$work/clients.json" --output-dir "$work/access"
python3 scripts/astra_auth.py add --auth-file "$work/clients.json" --output-dir "$work/render" \
    --name render-01 --branch daily-render --subtree videos --allow-fork --expires-in 3600
python3 scripts/astra_auth.py revoke --auth-file "$work/clients.json" --name agent
python3 scripts/astra_gateway.py --bin ./drift --store "$work/store" \
    --state "$work/state" --auth-file "$work/clients.json" --init
```

Use `$work/access/viewer.token` with the [Mac app](MAC.md) and `$work/render/render-01.token` with the [agent](CLOUD-CLI.md). The worker must first fork `daily-render` as shown there. Use the same auth file when editing grants. The example revokes the initial broad writer.

The service creates main only if missing. Omit `--init` when serving an existing store. For a development run on macOS, substitute `--reference` for `--bin ./drift`. That option uses the Python compatibility codec, with different CPU and reuse-verification characteristics. The production candidate uses Blood's pinned reader, fork and conditional apply. Keep the gateway's staging directory on a local POSIX filesystem supporting flock, SQLite and durable fsync.

For elastic capacity use a dedicated private `s3://bucket/prefix` as the store. Supply the server with the [SDK and scoped storage permissions](TEST-LAB.md#a-real-bucket-and-two-clients). Validate exact ranges, missing keys and conditional puts on your actual service first. Every stored version can incur storage, request and transfer charges. Aggregate capacity depends on that provider. Use a plain path for local storage. URI forms such as `file://` are rejected. Staging is bound to the local path or the SDK’s resolved endpoint, bucket and prefix. Changing that identity requires separate state. When upgrading from a build that used the raw S3 URL as its identifier, drain uploads, preserve the old state and start with fresh state.

## Protocol

All routes under `/v1` require one `Authorization: Bearer TOKEN` header. Do not put tokens in URLs. Use percent-encoded query values, including %2B for literal plus. JSON writes use Content-Type application/json and a Content-Length. The local HTTP adapter accepts up to 24 connections, 64 KiB JSON inputs, 32 MiB metadata responses, and 8 MiB binary bodies. Two JSON routes have larger limits. `POST /v1/patch` accepts up to 8 MiB including base64 and the optional `POST /v1/small` accepts up to 256 KiB. The service targets trusted, bounded workspaces. Keep the loopback-only transport behind a proxy with connection, timeout, rate, request and log controls. It does not support arbitrary untrusted tenants.

| Request | Result |
| --- | --- |
| GET /healthz | Unauthenticated process liveness only |
| GET /v1/access | This credential’s write branch and subtree, fork permission, expiry, per-file upload limit, optional patch limit and supported metadata fields. Null branch means read only |
| GET /v1/branches | List the branch names visible in this workspace |
| GET /v1/head?ref=main | Resolve to a commit |
| GET /v1/tree?ref=main | Pin a commit with its flat index. The root is implicit. Each entry contains path, kind, mode, nanosecond mtime and, for regular files, size and content_id. No file data or chunk lists |
| GET /v1/log?ref=main&limit=20 | Up to 100 first-parent commits, newest first |
| HEAD /v1/file?ref=ID&path=PATH | Size, strong ETag and range support, with no body |
| GET /v1/file?ref=ID&path=PATH | One byte range, verified before responding. Pin the ID returned by tree and keep the ETag stable |
| POST /v1/small | Read one bounded batch from a fixed commit when `GET /v1/access` advertises `batch_small: true` |
| GET /v1/meter | Workspace-wide process counters, reset on restart |
| POST /v1/fork | Create a new branch from an exact base ID, subject to a fork grant |
| POST /v1/apply | Publish ordered folder, rename, delete or permission changes in one conditional commit |
| POST /v1/patch | Change byte ranges or resize one existing regular file at an exact commit |
| POST /v1/uploads | Begin or resume using branch, base, path, size, sha256 and message |
| PUT /v1/uploads/ID?offset=N | Send the next block with X-Astra-SHA256 and Content-Length |
| POST /v1/uploads/ID/commit | Send an empty JSON object to verify and publish |
| DELETE /v1/uploads/ID | Cancel an unpublished stage owned by this credential |

For each regular file, `content_id` is lowercase SHA-256 hex over the ASCII string `astra-content-v1`, a zero byte, and each ordered chunk’s raw 32-byte digest followed by its 8-byte unsigned big-endian length. It excludes path, mode, time and pack location. It identifies chunk sequences, so a different chunking of identical bytes can produce a different ID. It is distinct from the full-file SHA-256 supplied at upload. [Viewing copies](VIDEO-PUBLISH.md) use this field to avoid showing a stale encode after an edit.

The [HTTP range protocol](https://www.rfc-editor.org/rfc/rfc9110.html#section-14) uses inclusive start and end offsets. A successful range returns 206 and an exact Content-Range. A malformed, multiple or unsatisfiable range gets 416 with the object size. A requested transfer over 8 MiB, including an unbounded GET of a large asset, gets 413. The gateway never silently substitutes an entire large file. A single strong If-Match validator protects subsequent reads. Each response carries X-Astra-SHA256 for its body. The meter counts verified file payload bytes handed to the HTTP layer, including buffered responses that a client might cancel. This excludes metadata, TLS, protocol overhead and server-side storage reads. `--trace` logs offsets and sizes, plus native reader I/O totals on reader shutdown.

### Optional small-file batches

Start the gateway with `--bin ./drift --batch-small`. Send `{"commit":"<full lowercase ID>","paths":["a","b"]}` to `POST /v1/small` with 1–2,048 distinct relative paths. Each must name a nonempty regular file of at most 16 KiB. A batch permits one chunk per file, 1 MiB total and 64 disjoint storage ranges after combining touching and overlapping spans in each pack.

HTTP 200 returns `application/octet-stream` in request order with `X-Astra-Commit` and `X-Astra-SHA256`. Use sizes from the same pinned tree to split the body. Check its length, commit, body digest and every single-chunk `content_id` before caching any bytes. Successful batches increment `small_batches`, `small_files` and `file_bytes`.

A client may send `X-Astra-Report-Layout: 1`. For a valid selection with multiple chunks in a file or more than 64 ranges, the gateway replies before reading packs with HTTP 422, `application/json`, exactly `{"error":"unsupported_small_layout"}`, `X-Astra-Commit` and `X-Astra-Request-SHA256`. The latter is lowercase SHA-256 hex over the request encoded by Python `json.dumps(fields, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()`. This reply has no file digest. Only this exact refusal for the same commit and request permits the [pinned mount](LIVE-MOUNT.md#choose-a-branch-or-a-fixed-commit) to continue with ordinary reads. Older gateways may ignore the header. Generic errors and failed verification still stop preload.

### Direct R2 download counters

The Mac’s direct R2 helper adds an optional `r2` object to authenticated `GET /v1/meter` responses. The existing top-level `file_bytes` still counts data sent toward clients. A 71-byte file read can fetch a 128 KiB verification frame from R2. Reading the same pinned span from a warm cache adds another 71 to `file_bytes` and zero to `r2.pack_bytes`.

| Integer field under `r2` | Scope |
| --- | --- |
| `received_bytes` | Sum of pack and metadata response body bytes consumed by the SDK, including repeated transfers |
| `pack_bytes`, `metadata_bytes` | File data packs, and separately refs, commits, pages and list responses |
| `get_requests` | Sum of `pack_requests` and `metadata_requests` |
| `pack_requests`, `metadata_requests` | Successful S3 GET responses in each category |
| `range_requests`, `list_requests` | Subsets counting 206 object responses and successful list pages respectively |
| `cache_hits` | Successful verified cache lookups for metadata, packs, chunks and frames. One file read can use several lookups |

These counters cover startup and all clients of one running R2 helper. They reset on reconnect. They exclude uploads, HTTP headers, TLS, failed S3 responses, bytes the SDK never returned, other machines and separate folder import, verification or restore processes. Read the meter before and after an isolated operation for its delta. Collecting the meter itself makes no storage request.

## Change files and folders

Read `GET /v1/tree?ref=main` and use its exact 64-character lowercase hex commit ID in `base`. For example, if `renders/latest.mp4` is the only item in `renders` and `published` is absent, send this JSON to `POST /v1/apply` after substituting the ID.

```json
{
  "branch": "main",
  "base": "<commit from tree>",
  "message": "Publish the final cut",
  "ops": [
    {"op": "mkdir", "path": "published"},
    {"op": "rename", "path": "renders/latest.mp4", "to": "published/final.mp4"},
    {"op": "chmod", "path": "published/final.mp4", "mode": 420},
    {"op": "delete", "path": "renders"}
  ]
}
```

The gateway evaluates 1–256 operations in order and publishes all of them together. A successful HTTP 200 returns `{"commit":"<new ID>"}`. Renames reuse stored content. Old snapshots remain readable after a delete. Use the upload routes for new file bytes.

- `mkdir` creates one absent directory. Create missing parents explicitly, in order. The optional integer `mode` defaults to 493 (octal 0755).
- `rename` moves a regular file or a directory with its contents to an absent destination. Its parent must already exist. A directory cannot move into itself.
- `chmod` sets the integer `mode` of a file or directory. Modes range from 0 to 511. For example, 420 means octal 0644. These are filesystem metadata. Gateway access still depends on the credential.
- `delete` removes one regular file or an empty directory. It never removes a directory recursively.

Both `path` and `to` must be nonempty workspace-relative paths within the write grant. Paths are limited to 4095 UTF-8 bytes and 255 per component. Empty components, `.`, `..`, NUL, direct edits to links and traversal through links are rejected. The server rejects duplicate or unknown fields, including local file sources. The 64 KiB JSON limit applies to the entire request. Messages allow up to 4096 UTF-8 bytes without NUL. The final blank-line-separated `Astra-Upload: <32 lowercase hex digits>` receipt is reserved for uploads.

Malformed requests return 400, oversized bodies 413 and writes outside the grant 403. A stale base, missing parent, occupied destination or other unmet file precondition returns 409 without publishing the batch. After a conflict or lost reply, inspect the branch tree and log before deciding what remains to do. This endpoint has no upload receipt. Replaying a successful request with its original base returns 409. Never blindly retry edits against a newer commit.

## Publish content and metadata together

Before sending an edit, check the capability associated with its route in `GET /v1/access`. The gateway advertises `upload_metadata: true` for full uploads and `patch_metadata: true` for sparse edits. Both routes accept the following optional top-level fields.

| Field | Meaning |
| --- | --- |
| `mode` | Integer from 0 to 511. For example, 384 means 0600 and 493 means 0755. |
| `mtime` | Signed 64-bit nanoseconds since the Unix epoch. Include `mode` when setting a timestamp. |

Omit unused fields. Zero is a valid value for either field. The server publishes the final metadata and bytes in one conditional commit. With no explicit mode, replacement and patch operations inherit the previous permissions and a new upload defaults to 0644. Gateway authorization still depends on the credential.

For full uploads, the requested fields participate in the stable upload ID. Check that every acknowledgement echoes the exact path, mode and any requested timestamp before proceeding. To resume, send the original request unchanged.

For sparse edits, the gateway uses the original `PATCH/1` manifest when no metadata was requested. With metadata it uses `PATCH/2`, which adds the mode, a timestamp presence flag and the signed timestamp after the part count. All three fields are eight-byte little-endian values. An absent timestamp uses flag 0 and value 0. A present timestamp uses flag 1. Both versions write the same v1 storage format.

Upgrade the Blood writer before the gateway and drive. A legacy writer rejects `PATCH/2` before publication. A mixed deployment can return HTTP 502. Reconcile the pinned history before retrying a failed request. When the gateway lacks the required capability, the drive keeps the edit queued. Never drop the requested fields or publish new bytes followed by a separate permission change.

## Edit part of a large file

Check `GET /v1/access` for `patch_max` before using `POST /v1/patch`. A server without this field may require a full upload. The following example replaces six bytes with `edited` halfway through an existing 2 GiB file. Substitute the commit ID from `GET /v1/tree?ref=main`.

```json
{
  "branch": "main",
  "base": "<commit from tree>",
  "path": "renders/scene.bin",
  "size": 2147483648,
  "message": "Update the scene marker",
  "keep": 2147483648,
  "parts": [{"offset": 1073741824, "data": "ZWRpdGVk"}]
}
```

Set `size` to the final length in bytes. Set `keep` to the smallest of the original length, the final length and every intervening truncate length. The server starts with the first `keep` original bytes, fills the remaining space up to `size` with zeros, then overlays the supplied parts. For example, shrinking to 10 bytes and later extending to 20 requires `keep: 10`, even if the original file was larger. This prevents discarded bytes from reappearing.

- Send up to 256 parts in ascending offset order. Each part has a nonnegative integer offset and nonempty canonical standard base64 with required padding. Parts must fit inside the final length and cannot overlap. Exact byte spans and complete 128 KiB dirty pages both work. Clip the final page at EOF. An empty array is valid for a resize or truncate followed by regrowth.
- The path, grant, message and exact base checks from `/v1/apply` apply here. The target must be an existing regular file. By default the commit preserves its permission bits, updates its modification time and returns HTTP 200 with `{"commit":"<new ID>"}` by default. A stale base or missing file returns 409. After an uncertain reply, check the branch head and inspect the pinned changes before retrying.
- The final length must fit `max_upload`. Decoded data and the new suffix length (`size - keep`) must each fit `patch_max`, currently 4 MiB. Before any pack I/O, the gateway charges the full lengths of affected original chunks against a 64 MiB limit. Exceeding a size limit returns 413. Reconsider the edit or use a conditional whole-file upload if the complete data is available. Never turn a conflict into an unconditional overwrite.

Both gateway modes use the [v1 frame patch writer](PATCHES.md). It verifies touched 128 KiB frames directly at storage, joins adjacent source reads and carries forward unaffected data from the pinned index. Dense edits and files near the metadata budget can require whole-chunk reads and writes. Appends can extend a short tail. Identical overwrites retain their chunk sequence. A fresh ingest of the same bytes with different boundaries can produce a different `content_id`. The gateway admits two patch requests at a time and shares publication capacity with uploads.

### Optional patch receipt

Send `X-Astra-Patch-Receipt: 1` to request a `receipt` object alongside `commit`. It contains `v` (1), the file's signed nanosecond `mtime`, its `content_id` and a `binding` checksum. An older gateway can ignore the header. If the field is absent, fetch the tree at the returned commit as usual.

For this request the gateway sets `DRIFT_PATCH_RECEIPT=1` on the Blood child. The writer derives the receipt from the final file entry and returns it only after the conditional ref update succeeds. The gateway checks the binding against the request before replying. With the reference writer or an older binary, the gateway reads the published commit and target page by immutable ID. Neither path follows a newer branch head. A malformed native receipt fails the request without a second publication.

To check `binding`, compute the lowercase hexadecimal SHA-256 of the following array encoded as compact ASCII JSON with Python's `json.dumps(values, ensure_ascii=True, separators=(",", ":"))`. Use the file's permission bits from the exact base and one `[offset, decoded_length, lowercase_sha256_of_decoded_data]` triple per part, in request order.

```text
[1, branch, base, commit, message, path, keep, size, mode, mtime, content_id, triples]
```

The checksum detects a mismatched reply. It relies on the same trusted gateway and transport as a tree response. Drive uses it for in-place overwrites, including explicit metadata changes. It checks the binding with the final mode and verifies any requested timestamp. Resize operations use the pinned tree. A malformed or missing reply after publication still requires normal history and byte checks before retiring an uncertain edit. There is no separate receipt lookup.

### Patch counters

After the first successful patch, `GET /v1/meter` reports cumulative counters for this gateway process.

| Counters | What they count |
| --- | --- |
| `patches`, `patch_bytes` | Successful patches and their decoded file payload. The payload already contributes to `upload_bytes`. |
| `patch_read_bytes`, `patch_pack_gets` | Source bytes verified and logical reads from packs for these patches. |
| `patch_write_bytes`, `patch_pack_puts` | Pack bytes and logical pack writes submitted by these patches. Several rewritten chunks may share one output pack. |

The gateway increments these counters after successful publication. They exclude metadata, HTTP and base64 overhead, storage retries and work done by failed or competing publications. Use provider logs to measure billed operations. In the synthetic 2 GiB gateway test a six-byte edit sends six payload bytes and rebuilds one 128 KiB frame with one pack read and one pack write. The other 127 original chunk locators carry forward unchanged. The affected 16 MiB chunk becomes 128 frame locators. [Local measurements](PATCHES.md#repeat-the-measurement) include the extra index bytes.

## Save new bytes under a different name

When an editor changes the contents and name together, send a single upload with `move_from`. The version at `base` must contain a regular file at the source path. The destination must be unused and its parent directory must exist. Both paths need write access. Stage the **entire new file** with the same offsets and checksums as an ordinary upload.

```json
{
  "branch": "shots",
  "base": "<pinned commit>",
  "move_from": "work/source.blend",
  "path": "work/approved.blend",
  "size": 12288,
  "sha256": "<full replacement digest>",
  "message": "Publish approved edit"
}
```

The successful JSON responses to initiation, each block, commit and cancellation echo both `move_from` and `path`. Check both paths byte for byte, including on an initiation replay. Older gateways reject the new field. Never silently retry as an ordinary upload. Omit the field entirely for a regular upload so existing stage IDs and receipts remain valid.

The commit renames and replaces the file under a single branch precondition and keeps its mode bits unless an explicit mode is requested. Other clients see either the old name with the old bytes or the new name with the new bytes. A lost commit response can be recovered by replaying the same request. Recovery verifies the receipt, the bytes at the destination and the absence of the old path. Missing metadata fails verification. A competing branch write can cause HTTP 409. Keep the local edit for review and refresh the branch before retrying.

## Durability and limits

Each upload has a stable ID derived from its immutable request and credential. Repeat the identical initiation request to obtain the last durable offset or published commit. The stage is private to that credential. Rotating it abandons unfinished stages. Each block reaches disk before SQLite records its end offset. A crash can leave an unacknowledged tail, which the next block overwrites. The server verifies SHA-256 for the complete file and asks the engine to create missing authorized parent folders and put the file in one commit. A stale base returns 409. Never silently republish at a newer base.

A receipt in the commit message permits recovery after losing the response to a successful branch update. On retry the gateway checks the first 64 first-parent commits for the matching direct child of the base and verifies the requested metadata and published chunk hashes against the original request and staged bytes. Beyond that history window, inspect the branch manually. A successful receipt persists before staging cleanup. Receipt records and idle uploads expire after 24 hours. Cancellation checks attempted publications against the branch before retiring a local stage. A confirmed competing direct child permits the losing worker to discard its stage. An ambiguous history can prevent cancellation. A completed publication survives a failed cleanup. The ledger tracks deferred cleanup and startup refuses unrecognized staged bytes or a missing ledger. Restore the matching database and files together. A failed full-file checksum before publication resets the durable offset to zero.

Defaults allow 32 GiB per file, 64 GiB of reserved staging across 256 unfinished transfers, two simultaneous publications and four pinned readers. Lower `--max-upload-bytes` and `--max-staged-bytes` to fit available disk. Reservations are accounting limits, not preallocated space. Allow room for the complete staged file, store growth, SQLite and temporary objects. Readers index a snapshot in memory. Concurrent first opens of the same commit share a reader. Opening another commit does not hold the reader table lock during storage I/O. Requests by branch always resolve the current head. Index and v1 page limits still apply. Use [audit and mirror](WORKFLOWS.md#retain-and-audit-history) for backup and independent recovery checks. Back up the state directory while the service is stopped if you need upload resume across a host loss. Maintain only one writer process per staging directory.

Run `python3 tests/test_astra_auth.py` and `DRIFT_BIN="$PWD/drift" python3 tests/test_astra_gateway.py` to exercise isolated credentials, range behavior, atomic edits, sparse writes, corrupt data, conflicts, restarts and a lost acknowledgment. Unset DRIFT_BIN for the reference path.
