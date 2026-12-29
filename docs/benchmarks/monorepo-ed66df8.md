# Git on the Astra v1 live mount

**Keep Git's object database, refs and index on local storage.** Use the mounted files as the working tree. This layout passed three end-to-end runs on a generated 32-package repository. Each run produced the same Git tree as ext4, compiled the expected executable before and after editing, and preserved the peer's update through a cold remount.

For an existing local Git directory with the matching object history and index, run commands like this. Use a separate local Git directory for each independent worktree.

```sh
git -C "$BACKED" --git-dir="$LOCAL_GIT" --work-tree="$BACKED" status
```

Git branches and commits stay in the local repository. Back up that repository separately. A Git branch switch does not switch Astra branches. Files edited on Git branch `topic` still published to the mounted Astra branch `shots`.

## Cost of the workflow

Medians of three fresh fixtures, in milliseconds. The last two columns count gateway file payload bytes and range responses for Astra. They were identical across all three trials. The [raw measurements](monorepo-ed66df8.jsonl) include individual timings, uploads, patch sizes and the separate on-mount Git probes.

| Operation | ext4 ms | Astra ms | Bytes read | Ranges |
| --- | ---: | ---: | ---: | ---: |
| First recursive file stat pass | 62.17 | 505.12 | 0 | 0 |
| Repeat recursive pass | 68.33 | 493.46 | 0 | 0 |
| First compile and run | 40.69 | 63.22 | 101 | 2 |
| Repeat compile and run | 37.08 | 80.45 | 0 | 0 |
| First Git status with fresh index | 12.17 | 2,788.96 | 41,260 | 1,027 |
| Repeat Git status | 9.16 | 206.88 | 0 | 0 |
| Create and switch to topic branch | 2.50 | 2.54 | 0 | 0 |
| Edit header, fsync, close and read back | 0.86 | 7.67 | 0 | 0 |
| Git status after edit | 5.25 | 304.34 | 16 | 1 |
| Rebuild and run | 31.98 | 75.43 | 84 | 1 |
| Stage, commit and verify clean status | 26.42 | 410.56 | 0 | 0 |
| Additional wait for publication | — | 311.30 | 0 | 0 |
| Independent replacement and stale writer check | 0.33 | 822.92 | 42 | 2 |
| Git status after peer edit | 5.44 | 222.00 | 38 | 3 |
| New daemon, retained index, same peer edit | — | 176.33 | 5 | 1 |

The first Git status took 2.64–4.75 seconds for just 41,255 bytes across 1,026 files. Repeated status took 187–285 ms with zero file payload. The repeat build was slower despite fetching no file bytes. Shared guest scheduling and metadata costs matter even with warm reads. A retained index made a large difference on restart. The same single unstaged peer edit appeared in every remount.

The first mount was ready in a median 186 ms. One separately measured tree response for the initial pin contained 203,361 bytes of metadata. Each trial's gateway meter counted 41,546 file bytes in 1,037 ranges, zero whole-file responses and one 17-byte patch upload. The patch appeared during the wait after Git commit. That wait measures remaining publication time. Local fsync and Git commit alone do not establish peer visibility. Counters exclude HTTP framing, metadata transfers, direct native seeding, the independent peer's native replacement and verification checkout.

## Correctness and limitations

- Both sides built a small C package and ran its binary from local scratch. The initial program printed 41 and the edited one printed 42. Git reported only the edited header before staging. Both Git object databases passed strict full `fsck`.
- The peer replaced a README while an old writable descriptor remained open. Astra rejected a mutation against the old branch pin and returned `ESTALE` on the old descriptor. On ext4 the old descriptor still wrote to the retired inode. Neither write changed the new pathname's bytes. The ext4 case is local replacement only. The Astra interval also includes native publication, refresh and rejection of the stale branch request.
- After unmount, the harness checked out the final Astra pin and compared every path and file byte against the expected tree. All three Git tree IDs matched `d12757cf547bb22a5921b2570f5887c649965cb5` before the peer edit.
- **A fully mounted `.git` remains unreliable.** In ten separate one-file probes with empty Git templates, nine commits reopened and passed strict `fsck` and blob comparison. One commit exited 1 with “unable to create temporary file: Resource temporarily unavailable” and “Error building trees”. Five Git metadata files had already published. All ten snapshots failed the sparse export client's reserved metadata name check. Ordinary `.gitignore` and `.gitattributes` files worked in the larger fixture.
- An earlier smoke run also exited 128 while writing a commit object. Ten further commit attempts under syscall tracing passed. The cause of the intermittent temporary-file failure remains unresolved. The successful monorepo results cover the external Git directory layout only.

## Reproduce

The guest ran x86-64 Linux 7.0.0-44-generic with ext4 temporary storage, Python 3.12.3, Git 2.43.0, GCC 13.3.0, libfuse 3.14.0, mfusepy 3.2.0 and Blood 0.0.25. Use the v1 source at `ed66df8` with `scripts/labs_monorepo.py` from `2f72725`. Run as a regular user with access to FUSE 3.

```sh
blood build --release -o drift
DRIFT_BIN="$PWD/drift" python3 -IB scripts/labs_monorepo.py --trials 3 --dotgit 10
```

The harness uses private, disposable loopback gateways and synthetic identities. It seeds equivalent Git repositories with local objects and rebuilds both indexes using `git read-tree HEAD`, so Git must populate file stat information. The first metadata and build passes share a fresh mount. Git status begins on a second fresh mount. A third daemon checks the retained index. Host filesystem caches stay enabled and ext4 runs first. The ten one-file probes in the raw data came from two batches of five. No public service or real repository participates.
