# What a verified folder copy preserves on macOS

**Keep the original until you have tested a restore.** The v1 receipt covers names, file data, entry kinds, regular file and directory modes, and exact symbolic link targets. Keep an independent backup if you rely on Mac metadata or shared hard links.

The [desktop folder helper](../scripts/astra_folder.py) applies the checks below with either the Python or Blood importer. See the [folder workflow](NODE-MODULES.md) and [verification contract](VERIFY-FOLDER.md).

## Before uploading

Pause writers and review hidden files. The helper inventories the entire selection before reading regular file data. It checks again when importing a previously reviewed folder and before publishing. Errors identify the category without disclosing local paths.

| Source | Desktop behavior |
| --- | --- |
| All names for a hard-linked file are inside the selection | Counts each name. Two names for a four-byte file count as eight bytes and restore as independent files. |
| Another hard link exists outside the selection | Refuses the folder, including an alias into a private root. Some pnpm trees share files with an external package store. Use a reviewed independent copy and leave the package store out. |
| Nonempty Mac resource fork, even with an empty data fork | Refuses the folder. Use a backup that preserves both forks. |
| Mac access control list (ACL) | Refuses ACLs on files, directories and symlinks. Dropping a deny-execute rule can make a restored file executable even when its mode matches. Preserve the permissions in a suitable backup. |
| Finder tags, quarantine attributes, ordinary extended attributes or hidden flags | These alone do not block copying. The receipt gives no assurance that they will survive restore. Treat restored executables as untrusted until independently checked. |
| Relative executable link such as `.bin/run → ../pkg/cli.js` | Preserves the target. Contained dangling links and cycles also remain links. |
| Absolute link, even to a file inside the selection | Refuses the folder. Selecting a larger parent cannot fix an absolute target. Regenerate a portable relative link in a trusted working copy. |
| FIFO, Unix socket or special permission bits | Refuses the folder before uploading. |

The helper accepts ordinary macOS temporary paths under `/tmp` and `/var` by mapping them to `/private`. Use physical paths for direct Blood commands. Keep other symlinks out of the local directory path. The helper rejects paths overlapping the store, its active disk cache or a supplied private root.

## Limits of the checks

The helper compares the number of names it found for each multiply linked inode with the filesystem link count. On macOS it reads ACL presence and regular file resource fork lengths without following links. A failed metadata lookup stops the operation. Verification applies the same policy to the supplied local tree.

Keep the source idle through verification. Blood opens the tree independently after the desktop check. A concurrent replacement can reach Blood before the helper detects it. In a synthetic test, replacing a reviewed file with a hard link of identical contents at that boundary left one unreferenced pack. Different bytes left no new pack. Neither advanced the branch. Standalone Blood commands bypass this desktop preflight.

## Before freeing space

Restore the pinned revision to a fresh local name. Open representative files with their usual applications and inspect permissions and metadata. Older revisions can already lack Mac metadata, and restore cannot reconstruct it. Modification times round-tripped at nanosecond precision on the test Mac but fall outside the receipt. Ownership, sparse allocation and APFS clone sharing also fall outside it.

The restore tests introduce a competing dangling symlink and a staged file with a second hard link. The first keeps its name, the second receives no payload, and neither failed restore leaves a temporary wrapper.

## Reproduce offline

Run from the repository root. The [fixture](../tests/test_folder_fidelity.py) uses generated files and a temporary local store. Mac checks require a volume supporting ACLs, resource forks and extended attributes. The fixture never executes restored content.

```sh
env -u DRIFT_BIN python3 -IB -W error tests/test_folder_fidelity.py -v
DRIFT_BIN="$PWD/drift" python3 -IB -W error tests/test_folder_fidelity.py -v
```
