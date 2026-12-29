# Decouple content transfer from branch publication

**Design proposal, not a v1 protocol change.** The local working folder is the fast filesystem path. A sync worker currently hashes a changed file, stages its entire content under an upload request that includes the branch head, then commits that file to the branch. If a closed 2 GiB render starts first, a 4 KiB save made during its transfer waits for that transfer and its branch commit. Publishing the small save first can invalidate the render's head-bound upload. The [interleaved benchmark](../tests/bench_small_edit_during_render.py) measures this queueing directly.

```mermaid
flowchart LR
  subgraph Local[Local APFS working folder]
    E[Editor saves 4 KiB file]
    V[Render closes 2 GiB file]
  end
  subgraph Data[Immutable content lane]
    C[Chunk upload and verification]
    S[Sealed content receipt]
  end
  subgraph Metadata[Priority metadata lane]
    Q[Small-file staging]
    CAS[Conditional namespace CAS]
  end
  V --> C --> S --> CAS
  E --> Q --> CAS
  CAS --> P[Peer-visible branch head]
```

The proposed invariant is that **content bytes have an identity and lifetime independent of any branch head**. A sealed content receipt can wait while unrelated metadata commits advance the branch. Only a short namespace operation needs the current head and path generation. Local writes and `fsync` continue to acknowledge local durability; a separate status reports when a peer can read the new head. Named version history and retention remain above this publication mechanism.

## Protocol sketch

1. The client persists a random 128-bit `intent_id` with the local inode identity, size, modification stamp, chunk profile and desired path. It streams chunks into a private workspace namespace. Each chunk is identified by a domain-separated digest over its bytes and length. The server verifies that digest before acknowledging a chunk. Repeating the same `intent_id`, chunk index and digest is idempotent; a different digest at that index is a conflict. Compute hashes during the streaming read instead of reading 2 GiB once to prehash it and again to upload it. Recheck the source inode and stamp after each chunk and before seal. A changed source cannot be sealed as the old file; already verified chunks can remain available for safe reuse.
2. A `seal` request lists the ordered chunk IDs, lengths and profile. The server verifies total length, complete chunk availability and an immutable manifest root. It returns an opaque `receipt_id` bound to workspace, actor, `intent_id`, manifest root, file length, profile and expiry. Retrying the same seal returns the same receipt. A receipt has no branch head and grants no read or publish authority by itself.
3. A `publish` request carries a separate persisted `operation_id`, current expected branch head, expected file generation, path, manifest root and receipt. The branch coordinator rechecks the actor's **current** branch and subtree grant, verifies the receipt and file preconditions, writes an immutable tree revision, then atomically advances the branch head. It records `operation_id → commit_id` durably in the same transaction. The head never refers to unsealed content. A fresh reader must verify the manifest and requested data frames.

The coordinator needs a genuine conditional head update. A plain R2 object write is not assumed to provide that transaction. A per-branch coordinator or transactional metadata store can serialize the short CAS; R2 holds immutable chunks and manifests. The Mac app and cloud agent use the same content and metadata protocol. For a private R2 bucket, the Astra service needs a scoped storage binding or an explicit direct-upload grant. Bucket credentials never become general branch-write authority.

## Identity, deduplication and scope

- `intent_id` distinguishes attempts. `receipt_id` proves one sealed manifest. `operation_id` identifies one publication. Reusing a key with different inputs returns 409; losing a reply never authorizes a new operation under the same key.
- Deduplicate **within a workspace**. Store chunk objects under a workspace-specific opaque key derived from the verified digest. Do not expose a global chunk-existence API or return different timing for another tenant's object. A stage can reference a prior chunk only if the caller can read the referenced immutable revision or has uploaded that chunk in this stage. Verify bytes on ingest and before a manifest becomes visible.
- Stage creation requires a write-capable workspace grant and consumes a bounded quota. Seal and publish recheck the actor and grant; revocation blocks publication of an old receipt. Publication checks the exact branch and path scope. Receipts are actor-bound by default; sharing one requires an explicit delegation.
- File generation in the CAS prevents delete-and-recreate ABA. A changed parent directory or renamed path requires a fresh namespace comparison. Content reuse alone never proves that a path is still the same file.

## Conflict and recovery rules

| Event | Required behavior |
| --- | --- |
| Unrelated branch commit during a 2 GiB stage | Keep uploading the same chunks. Rebase the short metadata operation after checking ancestry and the target path generation. Reuse the sealed receipt. |
| Concurrent edit of the same path | The first valid CAS wins the path. Keep the other sealed content and publish a conflict copy through a new conditional operation, or pause for review. Never silently overwrite. |
| Lost chunk acknowledgement | Query the stage by `intent_id`, verify the server's chunk digest and cursor, then resend only missing chunks. |
| Lost seal acknowledgement | Query by `intent_id`; accept a receipt only if its workspace, actor, manifest root, size and profile match the local journal. |
| Lost publish acknowledgement | Query `operation_id`. Return its recorded commit even if a later head exists. If the receipt record is unavailable, prove the operation from immutable ancestry and content identity; otherwise stop and preserve local state. |
| Client crash or token rotation | Keep the private local journal and sealed manifest. Reauthenticate, recheck the grant and resume or explicitly export the local file. Never clear uncertain state to make a retry pass. |

Active stages have a renewable lease and a per-workspace byte quota. A suggested starting policy is a 24-hour sealed receipt lifetime with explicit renewal and a seven-day idempotency tombstone; actual values need cost and offline-duration tests. GC marks chunks reachable from live heads, named pins, active readers and unexpired stages. It sweeps only after a grace epoch longer than in-flight operations and retains publish receipts or ancestry proof long enough for lost-ack recovery. A chunk shared by versions cannot be reclaimed when one version is unpinned. Expired unreachable stages can be removed without changing a published branch.

## Scheduling contract

Use two bounded lanes on the client and gateway. The small-file lane can stage and CAS a 4 KiB edit while the bulk lane uploads render chunks over separate connections. Bulk work yields after each chunk and receives a reserved share of service time so a stream of tiny saves cannot starve a large file. Use at most a small configured number of in-flight bulk chunks per workspace and apply backpressure before memory or disk fills. A bulk upload should never hold the branch CAS lock while sending bytes. The branch coordinator only verifies a sealed receipt and commits metadata under that lock.

The existing 2-second large-file quiet observation can avoid hashing an actively written render. Once a file is closed and stable, content staging begins. A new small save must remain eligible immediately, including while that stage is active. A large source that changes during staging gets a new intent; unchanged already verified chunks may be reused according to the chunk profile. A future delta policy should measure actual scene and video rewrites before changing the chunk layout.

## Executable comparison target

Use the same native Blood binary, hardware, fixture, block delay and script in both checkouts. The script creates a closed sparse render, waits until its first 8 MiB block is accepted, atomically saves a 4 KiB project file, then polls a separate peer until it verifies both files. The sparse fixture still sends the full logical file through the current v1 gateway. It writes only disposable loopback data. The `Staging.append` hook is the v1 trigger; a v2 implementation must expose the equivalent first-content-block event without changing the injection time.

```sh
DRIFT_BIN=/absolute/path/to/drift python3 -IB tests/bench_small_edit_during_render.py \
  --mib 2048 --block-delay-ms 25 --timeout 180
```

For a quick smoke run, use `--mib 16 --timeout 15`. One local native run at 16 MiB reported a 236.11 ms peer-visible small edit, a 171.87 ms render commit after the edit and `small_before_render=false`; this is a harness check, not a 2 GiB performance result. Record at least five paired runs in alternating checkout order. Compare `small_peer_ms` median and p95, `small_before_render`, uploaded bytes, duplicate blocks, render completion, peak stage memory and CPU. The candidate target on a Boat loopback is a peer-visible small edit before render completion in every run, p95 small visibility below 1 second, no render restart from a small unrelated CAS and byte-exact cold reads of both files. Report the hardware, binary hash, gateway revision and any block-delay configuration. Run a separate private R2 trial for cloud latency and storage charges.

Before deployment, inject failures after each chunk acknowledgement, seal and CAS; rotate or revoke a grant; race same-path edits and unrelated commits; expire a stage during recovery; and run GC while a reader holds an older pinned revision. A lost response cannot be called successful until a fresh process proves its exact operation and content.
