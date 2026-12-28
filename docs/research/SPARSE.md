# Sparse workspaces for source trees and scene assets

For a known task, extract the files the agent needs at a pinned commit. For a scene with unknown dependencies, start with a read-only mount and observe which assets the application opens. A third option suits a header probe or thumbnail reader that can seek within one large file. Give it a verified byte range.

These workloads differ along four axes. Which paths exist? How much metadata must the client load? What bytes cross the network? Which bytes must stay local? A small checkout can still have an expensive answer to the last three questions.

## What other systems teach us

| System | Behavior | Implication for Astra |
| --- | --- | --- |
| Git | [Cone mode](https://git-scm.com/docs/git-sparse-checkout) includes selected subtrees and files directly in ancestor directories. The [sparse index](https://git-scm.com/docs/sparse-index) collapses excluded subtrees into directory entries. [Blob filtering](https://git-scm.com/docs/git-clone) defers content, and [partial clone](https://git-scm.com/docs/partial-clone) can batch missing blobs during checkout. | Define path selection precisely. Optimize metadata and object fetches independently. Preserve the distinction between an omitted path and a deletion. |
| Git LFS | [Fetch](https://github.com/git-lfs/git-lfs/blob/main/docs/man/git-lfs-fetch.adoc) can filter objects by path without updating the workspace. [Checkout](https://github.com/git-lfs/git-lfs/blob/main/docs/man/git-lfs-checkout.adoc) uses local objects and preserves modified files. | Separate warming from writing. These commands select file objects. A 4 KiB probe inside a large asset needs a separate range interface. |
| Perforce | [P4 VFS](https://help.perforce.com/helix-core/server-apps/p4vfs/2026.2/Content/P4VFS/p4vfs-intro.html) syncs NTFS placeholders, hydrates on access and supports eager hotfiles. [Explorer controls](https://help.perforce.com/helix-core/server-apps/p4vfs/2026.2/Content/P4VFS/windows-explorer-and-p4vfs.html) distinguish downloading, keeping a file local and freeing space. | Offer separate policies for frequently reused scripts, an offline render set and disposable previews. |
| Meta | [Sapling profiles](https://engineering.fb.com/2022/11/15/open-source/sapling-source-control-scalable/) live alongside dependencies. [EdenFS](https://engineering.fb.com/2023/06/27/developer-tools/meta-developer-tools-open-source/) exposes the tree on demand and integrates with Watchman and Buck2. [Sapling](https://sapling-scm.com/docs/scale/axes/) budgets large files separately. | Version selections with the project. Avoid recursive scans by agents. Reserve metadata capacity so a texture scan cannot evict the working index. |
| Unreal Engine | [Virtual Assets](https://dev.epicgames.com/documentation/unreal-engine/overview-of-virtual-assets-in-unreal-engine) separate asset metadata from editor bulk payloads. Failed payload retrieval can interrupt work. | Externalize reusable assets where the authoring format permits it. Record dependencies and surface fetch failures before rendering. |

First-byte latency alone can hide downloads. For example, [Windows Cloud Files](https://learn.microsoft.com/en-us/windows/win32/api/cfapi/ne-cfapi-cf_hydration_policy_primary) can require a complete file for a one-byte read. Its progressive policy can return that byte early and keep downloading until completion or last close. Measure through close and network idle. These are platform options, independent of any particular P4 configuration.

## Astra 0.4 results

[The measurements](../ASSETS.md) confirmed that the two-file 0.3 checkout can fetch a full shared pack. In 0.4 the same selection fetches one contiguous 8 KiB payload, and the 32,768-sibling case takes three reads including metadata. The projected tree still needs the full commit descriptor. The explicit prefetch command still warms complete packs. The new [Blender scanner](BLENDER.md#try-the-read-only-scanner) is a first task profile for linked scenes.

## Astra 0.3.0 baseline

| Operation | Metadata | Payload on a cold cache |
| --- | --- | --- |
| `stat` or `cat` | Commit and matching page | `stat` reads no payload. `cat` verifies chunks or 128 KiB frames for small ranges in framed chunks. |
| `checkout REV NEWDIR --only PATH` | All pages | Creates ordinary complete files. Within a pack, one selected chunk occurrence smaller than half the pack gets a range read. Two occurrences trigger a full pack read, even for two tiny files. |
| `prefetch REV --only PATH --cache DIR` | All pages | Verifies whole selected packs. `--metadata` skips payloads and still loads every page. [Cache admission and eviction](../CACHE.md) can defeat offline reuse. |
| `serve` and the [streaming mount](../STREAM.md) | Full index at startup | Lazy verified reads. `--prefetch-packs` can read a whole shared pack on first access. |

For current behavior see [command dispatch](../../main.blood), [metadata projection](../../objects.blood), [selection and transfer](../../read.blood) and [stream startup](../../stream.blood). Repeated `--only` selectors include exact paths, ancestors and descendants. Select siblings and symlink targets outside that set explicitly. **A full `push` of this directory deletes omitted paths.** Use [explicit edits](../APPLY.md) against the pinned base. Selection alone provides no access control.

The [gateway benchmark](../RESULTS.md#kernel-mount-performance) sampled 192 bytes of a 3 MiB asset. Pack prefetch reduced logical GETs from seven to four while increasing bytes including metadata from 456,584 to 3,147,225. Use range reads by default for probes. Measure dense workloads separately.

## Implementation order and acceptance checks

1. **Skip unrelated pages.** Implemented for 0.4 checkout and prefetch. Use the [v1 page directory](../FORMAT.md#namespace-and-lookup) for exact paths and ancestors. Seek separately to the page containing the start of each `path/` prefix and scan through its end. `shot.note` can sort between `shot` and `shot/mesh`. Test this across page boundaries, exclude `shot2`, deduplicate overlapping selectors and compare results with full-tree filtering. Check page hashes, boundaries and parents. Keep full verification available.
2. **Plan transfers by unique bytes.** Adjacent and overlapping spans shipped in 0.4. Deduplicate identical locators, merge nearby reads within a budget and verify each requested span. Test one and two tiny files at opposite ends of a 4 MiB pack. In sparse mode both should avoid the whole pack. Keep dense mode competitive on a full compile.
3. **Save a task profile.** Record the commit, selection and expected chunk IDs outside the writable tree. Include linked libraries, required tiles and frame ranges. Report unresolved dependencies. Preserve dirty files on profile changes. Evict only reconstructible cache data. Prove offline readiness by opening the pinned set with the origin disconnected. Return an explicit error for missing data.
4. **Replay on both guests.** Compare cold and warm checkout, lazy mount and warmed mount on the same scene. Include directory listing, a thumbnail scan, concurrent readers, a save and a render. Check output against full extraction and verify that a moving branch cannot change open bytes. Record time to first useful frame, metadata and payload GETs, actual transferred bytes through idle, peak memory and disk, and duplicate fetches.
