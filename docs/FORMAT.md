# DriftFS v1 storage format

A reader needs the store address and a branch name or commit ID. Normal snapshot lookup requires no bucket listing. Listing branches or inventorying a store requires listing the corresponding prefixes. These key names and encodings belong to this project alone.

| Object key | Value | Update rule |
| --- | --- | --- |
| refs/BRANCH | 64 lowercase ASCII hex characters, no newline | Conditional PUT |
| commits/HH/HASH | UTF-8 JSON snapshot descriptor | Immutable |
| pages/HH/HASH | zlib-compressed JSON list of path and metadata pairs | Immutable |
| packs/HH/HASH | Concatenation of raw chunks, no header or padding | Immutable |

HASH is lowercase SHA-256 of the stored bytes and HH is its first two characters. Hashes identify stored bytes independently of any S3 ETag. JSON uses sorted keys, ASCII escapes and compact separators. The Blood writer emits the same canonical JSON as Python’s json.dumps with ensure_ascii, sort_keys, allow_nan=False and separators (comma, colon). Most pages use zlib level 1. The reference writer uses filtered level 4 for pages containing a file with two or more 128 KiB locators. Readers hash before decoding. A different compressor may prevent page reuse while encoding identical logical state.

## Namespace and lookup

A descriptor contains v=1, parents (zero, one or two IDs), message, time_ns, nonce (32 lowercase hex digits), and pages, a sorted array of [first_path, page_hash]. Entries in each page are [path, attributes] pairs sorted in Python Unicode order. The root is the empty string. All other paths are relative slash-separated names with no empty, dot, dot-dot or NUL component. Every parent must be an explicit directory. Use UTF-8 filenames. The original Python writer can represent additional Linux names through surrogate escapes. The Blood implementation rejects those names.

Starting at the first path, break after a path whose SHA-256 over os.fsencode(path) ends in a zero byte, or after 1,024 entries. Split oversized pages recursively to stay under 64 MiB uncompressed. The root records the actual boundaries. Changing a file usually changes one page. Path insertions can affect later pages until a stable break. There is no separate directory object per path. Renaming a subtree changes every path in it, while preserving the chunk references.

Each entry has kind, mode (low nine bits) and mtime (Unix nanoseconds). A dir adds no fields. A link stores its original target as a nonempty relative string without NUL. A `..` component may ascend from the link's containing directory as far as the workspace root, only before the first named component. Ignore empty components and `.` when applying this rule. For example, `.bin/tool → ../pkg/cli.js` is valid. A link at the root pointing to `../pkg` or a target of `alias/../pkg` anywhere is invalid. A named component could itself be a link. Never cancel it against a subsequent `..`. Recheck containment after renames, at permission boundaries and when [restoring a folder as a new root](NODE-MODULES.md). Older readers that forbid every `..` reject pages containing these package links.

A file adds size and chunks. Chunks concatenate in file order. An empty file has zero chunks. A locator has this order

```text
[chunk_sha256, length, pack_sha256, pack_offset, pack_length, frame_hashes]
```

To resolve an unopened file, binary-search the last first_path at or before its name. Load and verify just that page. A cold lookup by branch costs one mutable ref GET, one immutable descriptor GET and one page GET. An open view never re-resolves the branch. For a 4,096-byte file at pack_offset 172,032, the exact inclusive HTTP range is bytes=172032-176127. A full checkout groups references by pack and writes each file at its logical offset. Checkout creates symlinks last and restores directory mtimes after children.

## Physical layout

For whole-file ingest, the normalized Gear algorithm in `chunk/chunk.blood` defines the exact v1 chunk boundaries. `reference/driftfs/chunk.py` is an independent implementation used in the compatibility tests. Minimum 256 KiB, normalization point 2 MiB, forced cut 16 MiB, short tail allowed. These are content deduplication boundaries. Distinct new chunks are appended to packs with a 4 MiB target. A chunk exceeding the target occupies its own pack. Small files from one pass commonly share a pack. A locator is filled only once its pack is sealed. When fresh input matches a parent locator, the writer rereads the referenced pack at the origin and verifies the matching chunk and its frames before reuse. It groups those checks by pack and avoids a new upload. A full ingest indexes the parent snapshot and the current pass. A point replacement indexes only the affected page. Deduplication across unrelated histories is opportunistic at pack granularity.

For a chunk larger than 128 KiB, frame_hashes contains SHA-256 digests of contiguous 128 KiB frames starting at chunk offset zero. The last can be shorter. Chunks of at most 128 KiB have an empty frame array. The [gateway patch writer](PATCHES.md) may reuse individual frame digests as ordinary chunk digests with the same physical spans. This can change chunk boundaries without changing the v1 schema. A pack may supply both a larger original chunk and overlapping frame locators for a patched copy. Requests for less than half of a large chunk fetch covering frames, larger requests fetch that chunk. Exact short-file reads fetch the range and check the chunk hash. Full checkout reads each distinct referenced pack once, potentially including obsolete or unselected data. A partial checkout loads candidate metadata pages for the selected paths, their ancestors, and the sorted prefix range of each selected directory. A page starting with a sibling can straddle a prefix boundary. Selected paths must all exist and form a valid projected tree. Checking a projected tree cannot detect damage confined to excluded pages.

Partial checkout uses a verified cached pack when available. Otherwise it sorts physical spans by offset, verifies cached chunks and counts the union of missing spans. At half a pack missing or more it fetches the full pack. When the selection covers at least half a pack, [more than eight disjoint misses](benchmarks/workset-hot-chunks.md) also trigger a full fetch. A full fetch checks the pack hash and every selected locator, including earlier hits. Otherwise the engine merges adjacent or overlapping misses, requests no gap bytes and checks each chunk before use. Duplicate locators share transfers. A partial range is never cached as a complete pack. Explicit `prefetch --only` still warms entire packs.

Each invocation can use a private disk cache keyed by store and endpoint, then by SHA-256. A hit is rehashed before use. The Blood CLI installs verified bytes with atomic replacement. The cache accepts whole packs, chunks, frames, commits and metadata pages. With [a configured budget](CACHE.md), readers evict verified files in installation order. Concurrent misses can still perform redundant fetches. Branch names always resolve at the store. Publications, verification, mirroring and audit bypass cached contents. `verify` checks the descriptor, pages, tree invariants, packs, chunk spans and frames for one snapshot. Add `--history` to follow all parents. The optional [Linux reader](STREAM.md) also retains up to 512 read buffers of 128 KiB per mount and can prefetch one shared pack at a time.

## Writing and sharing

1. Resolve the destination head. Require the supplied base ID to match, or require absence for creation.
2. Upload immutable packs. Wait for successful completion, then upload changed metadata pages. Unchanged parent pages reuse references.
3. Publish an immutable commit with parent IDs. The random nonce distinguishes new states even when restoring old bytes.
4. Create or change the branch by one conditional PUT. Creation uses If-None-Match with a wildcard. For a successor, the S3 adapter rereads the head and its ETag together, checks the expected ID again and sends If-Match with that ETag. The local adapter uses flock plus atomic same-directory replacement and fsync.
5. The successful conditional write is the visibility boundary. A failed condition leaves the branch at its winning state. No deletion is required for correctness. Reconcile ambiguous failures by reading the branch.

A branch fork reads one ref and conditionally creates a second 64-byte ref. Forking a raw commit ID verifies its presence at the origin first. Neither copies data. Merge finds an unambiguous maximal common ancestor and compares paths, logical chunk sequences, modes and symlink targets. Disjoint changes combine, identical changes coalesce, competing changes or invalid directory ancestry fail. Ambiguous merge bases are rejected. Merge scans history and is intended for small histories. Revert verifies the target snapshot at the origin and points a new commit at the restored state. A normal incremental update assumes the unchanged portions of an existing snapshot remain intact. Run a full history check or audit to validate that assumption.

An [integration plan](WORKFLOWS.md) combines direct children of a shared base in list order. The coordinator checks path grants and verifies changed file data from the origin. Each intermediate commit has the previous result as first parent and its proposal as second parent. The final conditional update moves the branch straight from the common base to the last merge. All of these operations use ordinary v1 objects. The first-parent change feed can therefore contain more than one commit per publication.

The [exact promotion command](WORKFLOWS.md#publish-an-exact-tested-id) reuses an existing commit. It requires a strict first-parent fast-forward, checks new snapshots at the origin and writes the target ref conditionally. The history and object encoding stay at v1.

## What would change for a live shared service

Live concurrent editing needs a separate coordination design. A likely next step is a per-drive sequencer that orders batches of inode and directory operations, plus a change stream with sequence numbers, reconnect and cache invalidation. Explicitly choose the durability boundary for write, fsync, snapshot and shutdown. The existing [local checkpoint](RECOVERY.md) protects linked files and names after successful file or directory sync. Shared durability would require replication and coordination beyond that local boundary. Benchmark creation, close, fsync and remote visibility separately. Avoid a synchronous branch CAS for every syscall.

For large deployments use a paged directory or inode index, sparse writable extents with a local journal, and a scan-resistant cache. Add encrypted, authenticated metadata and scoped short-lived credentials before exposing multi-tenant workloads. Garbage collection must account for all branches, retained history, active writers and pinned readers. A safe implementation would separate reachability marking from deletion with a grace period and generation fencing. Never infer liveness from the latest branch alone.
