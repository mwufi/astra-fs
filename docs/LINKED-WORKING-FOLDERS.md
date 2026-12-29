# Linked dependency trees in working folders

## Decision

Add an explicit **Sync dependency trees** mode to the ordinary Mac and Linux
working-folder client. It must reproduce the default, per-project pnpm layout
as ordinary files, directories and relative symbolic links on a second machine.
It must not promise a portable copy of pnpm's optional global virtual store.
The existing [one-shot folder import](NODE-MODULES.md) remains the way to
archive a quiet tree before continuous sync supports it.

This mode is opt-in because a package tree can include hidden credentials and
hard links to files outside the selected folder. Show a preflight inventory of
included paths, protected names, internal symbolic links, external link
targets, hard-linked regular files, logical bytes and executable files. A
protected name or an unrepresentable link stops the whole tree. Never report a
partial `node_modules` as synced.

## What the current client does

| Surface | Current behavior | Consequence |
| --- | --- | --- |
| Local scan | `ignored()` skips every dot component; `Folder.scan()` requires a regular file with one link | `.pnpm`, `.bin` and hidden package metadata disappear; default pnpm package files fail because they are hard-linked to its store. |
| Remote scan | `remote_files()` skips dot components and rejects `link` entries | A peer cannot hydrate a published pnpm tree. |
| Comparison | `Plan` distinguishes directories from files by `sha`/`id`; no link type or mode version | A link could be mistaken for a deletion or file conflict. Executable bits cannot round trip. |
| Installation | `Folder.install()` stages and journals regular files only | A remote link needs its own no-follow, crash-safe install and recovery path. |
| Publication | `Sync.publish()` rejects source link counts above one; its payload omits mode | A hard-linked source cannot upload and an executable may restore without execute permission. |

Code seams: `scripts/astra_sync.py` at `ignored`, `Folder.scan`,
`remote_files`, `Plan`, `Folder.install`, `Sync.publish` and `Sync.reconcile`.
The v1 workspace format already has relative `link` entries and conditional
`symlink`, `chmod` and delete operations. Keep that representation; do not add
a new remote hard-link type. The Mac NFS drive already has `readlink` and
`symlink` operations. The working folder is the missing adapter.

## Sync contract

1. Scope hidden-name inclusion to selected dependency trees. Include their
   `.pnpm`, `.bin`, `.modules.yaml`, `.package-lock.json` and other reviewed
   package paths. Keep `.git`, credentials and protected names outside the
   mode's automatic grant. If such a path exists inside a selected tree,
   block with its path and require the user to exclude or review it; never
   silently skip it. Do not interpret `.gitignore` as a sync policy.
2. Walk directory descriptors with no-follow opens. Read links with `lstat`
   and `readlink`, never by opening their targets. Preserve each relative
   target string. Validate it against the selected subtree and write grant
   using the format's target rules, then resolve chains against the captured
   namespace. Reject absolute, escaping or changing targets before any
   publication. A link to a workspace package outside the selection requires
   selecting a common parent. A global-store link outside the selection
   requires a separately reviewed portable copy.
3. Treat hard-linked regular files as **bytes at each path**, not shared inode
   identity across machines. Keep the source link relationship unchanged.
   Pin an `O_NOFOLLOW` descriptor, verify owner, device, inode, link count,
   size, mode, timestamps and content through transfer and before accepting
   the remote receipt. A local change through an external alias must trigger
   a later scan even if no event arrived inside the folder. Reject an alias
   of the credential or private state inode. An external hard link cannot be
   proven free of secrets from its inode alone; require explicit inventory
   review before enabling this mode.
4. Put a kind and mode in each baseline row. A file, directory and link at
   one path are different states. Compare the exact link target separately
   from file-content digests. Preserve executable bits for reviewed package
   files while keeping private owner permissions and rejecting setuid,
   setgid, devices, sockets and ACL claims. Type changes and concurrent
   retargets yield a conflict or a pause, never an implicit delete.
5. Publish a link with conditional metadata operations against the trusted
   branch head. Journal an incoming link with its target, expected old inode
   and accepted revision before displacing a local name. Stage and install
   without following either link. Recovery must finish the local journal
   offline only when its revision equals the durable trusted head, then
   prove branch ancestry before accepting peer changes. Keep uncertain
   publications pending for review, as with regular files.
6. A dependency tree is not a single atomic live transaction. Package
   installers may rewrite thousands of names while sync runs. Offer a
   **Pause sync during install** workflow or snapshot a closed tree and
   publish it as one reviewed import. Do not claim a live `pnpm install`
   is immediately consistent on peers. Preserve the existing 32 MiB default
   incoming-file limit and show deferred files in the preflight.

## Implementation order

1. **Prevent false success.** A selected `node_modules` with excluded hidden
   entries now reports an incomplete-tree error instead of publishing the
   visible subset. Existing visible link and hard-link checks also stop the
   pass. Add a preflight inventory and an opt-in setting before enabling sync.
2. **Typed plan.** Version the private ledger schema, add kinds and modes,
   and retain the existing trusted-head and pending-upload fences. Migration
   of a nonempty older ledger needs review; equal bytes do not prove that
   history or file types stayed the same.
3. **Links.** Add no-follow scanning, remote link comparison, conditional
   publication, journaled install and recovery. Test link retargets and
   file-to-link transitions before enabling the Mac setting.
4. **Hard-linked files and modes.** Add the reviewed copy-by-value policy,
   source revalidation, execute-bit publication and restore. Verify that
   replacing one name never modifies another hard link or the package store.
5. **Qualification.** Run the same fixture through two Linux clients and a
   Mac working folder, then through a fresh read-only checkout. Measure a
   10,000- and 100,000-entry tree; large namespaces still require the indexed
   reconciliation work in [ROADMAP.md](ROADMAP.md).

## Acceptance tests

| Fixture or fault | Required result |
| --- | --- |
| Default pnpm-style `.pnpm` and `.bin` tree, files hard-linked to an external disposable store, executable CLI | Mac and Linux restore exact paths, link targets, bytes and execute bits; Node can load a package and run the CLI. Remote files are independent inodes. |
| Opt-in disabled | Current ordinary-folder policy remains unchanged, but a selected dependency tree cannot claim a complete sync while required hidden entries were omitted. |
| Absolute link, `..` escape, global-store link, dangling chain, cycle, token inode hard link | Preflight fails before any branch or local mutation. Existing local bytes and the current branch stay unchanged. |
| Concurrent retarget or external hard-link edit during scan, upload or install | No stale content is accepted; replan or retain a conflict copy. A separate hard-link name remains intact. |
| Kill before/after journal, displacement, link creation, branch CAS and ledger update | Restart preserves a visible or recoverable local name and never clears an unproved intent. Rewind pauses before peer bytes replace local bytes. |
| Two peers edit link target, file bytes and executable mode | Independent edits converge; competing edits remain reviewable, including after a lost response. |
| 10,000 and 100,000 entries | Record first hydrate, warm scan, one-file publish p50/p95, gateway requests, transfer bytes, CPU, RSS and peak staging on Mac and two Boat guests. No speed claim without these numbers. |

The design follows [pnpm's current per-project layout](https://pnpm.io/symlinked-node-modules-structure)
and distinguishes its [optional global virtual store](https://pnpm.io/global-virtual-store).
The global layout points outside a project and needs a portable materialization
step or a shared trusted store on every machine.
