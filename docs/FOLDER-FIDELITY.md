# What a verified folder copy preserves on macOS

**Keep the original and an independent backup if Mac metadata or hard links matter.** A v1 receipt covers file data, names, kinds, regular file and directory permission bits, and exact symbolic link targets. A successful restore can still lose data held entirely in a resource fork or change who can execute a file.

These observations apply to the [desktop folder helper](../scripts/astra_folder.py) with either the reference importer or the Blood importer and a local store. Planning and exclusive restore use the same Python code in both runs. See the [folder workflow](NODE-MODULES.md) and [verification contract](VERIFY-FOLDER.md).

## Before uploading

- Pause writers and review hidden files as well as visible ones. A second hard link inside the selected folder counts as another regular file. Two names for one four-byte file counted as eight bytes and restored as two independent copies. Editing one restored copy left the other and the source unchanged.
- **Keep every hard-linked name inside the selected tree.** Before reading regular file data, the helper counts the selected names for each multiply linked inode and compares the count with its filesystem link count. A name outside the selection stops the operation, including a link into a private root. Some pnpm trees share files with an external package store. Use a reviewed, independent copy. Avoid pulling an entire package store into the selection.
- Keep the source idle through verification. The helper rechecks link counts and file identities before publication. Blood opens the tree independently. An edit after preflight can cause an aborted import to leave unreferenced objects. The manifest binds reviewed bytes and names but omits inode numbers and link counts. Standalone Blood commands do not run this desktop policy.
- A relative executable link such as `.bin/run → ../pkg/cli.js` works. An absolute target is rejected even if it points inside the selected folder. Selecting a larger parent cannot fix an absolute target. Regenerate a portable relative link in a trusted working copy. Contained dangling links and cycles survive as links. Verification checks the raw target and cannot tell you whether the program works.
- A FIFO, Unix socket or file with special permission bits stopped both review and a subsequent import using an earlier valid plan. The error described the category without disclosing the local pathname. The local store gained no objects and the branch stayed at the original revision. Devices were outside the fixture.

## Before freeing space

Restore the pinned revision to a fresh local name. Open representative files with their usual applications, inspect access controls and check for missing metadata before making any cleanup decision. The v1 receipt does not report the following losses.

| Synthetic source on the test Mac | Verified restore |
| --- | --- |
| Empty data fork, nonempty `com.apple.ResourceFork` | Zero-byte regular file with no resource fork. The plan had the same manifest as the plain empty file. |
| Custom extended attribute and `UF_HIDDEN` flag | Both absent. Finder tags also fall outside v1. |
| Mode `0755` with an ACL denying execution to everyone | Same mode, but the restoring account gained execute access. The test checked access without running the file. |

Regular file and directory modification times round-tripped at nanosecond precision in this fixture. The manifest excludes timestamps. Ownership, sparse allocation and APFS clone sharing are outside the check. Keep a metadata-preserving backup when these properties matter.

The helper accepts ordinary macOS temporary path spellings under `/tmp` and `/var` by mapping them to `/private`. Direct Blood commands require physical paths. Other symlinked ancestors were refused. During restore a competing dangling symlink kept its name, and a staged file given a second hard link received no payload. Both failed restores cleaned up their temporary wrappers.

## Reproduce offline

Run from the repository root. The [fixture](../tests/test_folder_fidelity.py) uses generated files and a temporary local store. The Mac checks use an ACL-capable volume supporting resource forks and extended attributes. No package or restored executable runs.

```sh
env -u DRIFT_BIN python3 -IB tests/test_folder_fidelity.py -v
DRIFT_BIN="$PWD/drift" python3 -IB tests/test_folder_fidelity.py -v
```

At `ff9e879` an alias inside the source could publish the bytes of a file under a private root. The regression checks that review and import both refuse an incomplete set of hard links before opening a file for data or launching the native importer.
