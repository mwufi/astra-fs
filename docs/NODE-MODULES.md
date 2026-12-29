# Copy a directory into Astra

Before copying, review the [folder fidelity checks](FOLDER-FIDELITY.md). In particular, package managers can hard-link files into a shared system cache outside the selected directory. Use a self-contained source in that case. Confirm the restore in a fresh directory and keep your original until it passes.

For the Mac workflow, see [private R2 setup, copying and recovery](PRIVATE-R2.md#move-a-folder-in-stages).

Use the folder importer for an existing, quiet directory such as `node_modules`. It packs small files together, preserves real relative links and executable bits, and publishes the entire folder as one commit. Existing files and previous revisions stay in the workspace. The importer leaves the source in place.

## Before copying

- Stop package installs, builds, dev servers and other writers. Astra checks for changes during capture, but a live source can change again after a check.
- Pick the smallest self-contained folder that has everything you want. The importer includes **all hidden files**, including `.bin`, `.package-lock.json`, `.env`, `.npmrc` and `.git` if present. Review for private keys, credentials and unrelated data before uploading. Keep application settings, caches and the store separate.
- Choose a **new** relative path such as `Projects/demo/node_modules`. The importer creates missing parent directories. It refuses an existing destination, a symlink in place of a parent or a conflicting Mac filename.
- Confirm the workspace is backed by your intended store. A local workspace uses local disk. An R2 workspace needs an existing private bucket and an initialized Astra branch. The importer shares the Mac helper's configured store. Keep bucket credentials away from project code and agents.

## Copy, verify and recover

| Step | What Astra does | What to check |
| --- | --- | --- |
| Plan | Reads the branch head and local files. Computes a manifest without publishing or uploading. | Review destination, file count, directory count, link count and logical bytes. |
| Import | Rechecks the manifest and branch, packs reviewed bytes, then publishes with one conditional ref update. | Save the returned commit ID and manifest. Refresh the workspace to see the new folder. |
| Verify | Compares the local directory to that exact commit and reads selected content from the origin to check its chunks and frames. | Confirm the same manifest. Keep the original if verification fails. |
| Restore | Downloads the selected folder from a pinned commit, reads the files back and creates links last. Publishes a new local folder with an exclusive rename. | Open the restored files and test the project from a clean directory. |

The native Mac build uses the [Blood verifier](VERIFY-FOLDER.md), which reads just the union of selected byte ranges, combining adjacent or overlapping spans within each pack. The reference verifier and the restore tool read each selected pack in full. A pack can include nearby data. These checks are separate from ordinary on-demand reads. Neither operation needs the branch to stay at the imported commit. Restoring requires enough free local space for the folder.

If the source or branch changes, recheck the current workspace and plan again. A network failure during publication can leave the outcome unknown. Check the branch head and destination before retrying. A failed or cancelled transfer can leave unreferenced immutable objects. Cancellation checks run up to the start of publication. An in-flight conditional write can still finish.

**Freeing space is a separate decision.** Keep an independent backup of irreplaceable data. Verify the pinned revision and test a restore before considering any local cleanup. Importing a folder does not redirect the original path, change Node's module search path or automatically mirror subsequent local edits. Native dependencies may need a rebuild on a different OS or CPU. Run package code only from a trusted source.

## What survives

- The manifest binds the workspace path, names, kinds, regular file and directory modes, file lengths, ordered chunk digests and lengths, and exact link targets. Directory counts include the selected root. Byte counts sum regular file lengths, including each hard-linked name.
- Astra preserves regular file and directory timestamps when the target filesystem supports them. Modification times and symlink permissions are excluded from the manifest. Hard-linked files restore as independent regular files. Owner, ACLs, extended attributes, Finder tags, resource forks and sparse allocation are outside this format. Keep a separate backup if they matter.
- `.bin/astra-example → ../@scope/astra-example/cli.js` is an ordinary link. It opens the executable in the same tree. The importer never follows source links. It permits leading parent steps that stay inside the selected folder and rejects parent steps after a named component. A link to an external workspace package requires selecting a common parent and reviewing its other contents. Contained dangling links or cycles remain links. A smaller restore selection must satisfy containment again. See the [format rules](FORMAT.md#namespace-and-lookup).
- The importer rejects absolute links, special permission bits, devices, sockets, FIFOs, changes of filesystem device inside the tree, symlinked local ancestors and names that cannot fit the portable path limits. It does not silently omit these paths. The root `.astra.json` workspace path is reserved.

## Reproduce locally

Run this from the repository root with Python 3.10+ on macOS or Linux. It uses temporary generated files and a disposable local branch.

```sh
python3 -B - <<'PY'
from pathlib import Path
from tempfile import TemporaryDirectory
from reference.driftfs.repo import Repo
from scripts.astra_folder import run

with TemporaryDirectory() as tmp:
    root = Path(tmp)
    initial = root / "initial"
    initial.mkdir()
    (initial / "keep").write_text("existing workspace")
    repo = Repo(root / "store")
    repo.push("main", initial)
    src = root / "node_modules"
    (src / ".bin").mkdir(parents=True)
    (src / "pkg").mkdir()
    cli = src / "pkg/cli.js"
    cli.write_text("#!/usr/bin/env node\nconsole.log('example')\n")
    cli.chmod(0o755)
    (src / ".bin/example").symlink_to("../pkg/cli.js")

    path = "Projects/demo/node_modules"
    args = dict(branch="main", source=str(src), path=path)
    plan = run(repo, dict(action="plan", **args))
    print(plan)
    copied = run(repo, dict(action="import", **args,
                            base=plan["base"], manifest=plan["manifest"]))
    pin = dict(path=path, revision=copied["commit"])
    verified = run(repo, dict(action="verify", source=str(src), **pin))
    out = root / "restored"
    restored = run(repo, dict(action="restore", destination=str(out), **pin))
    assert verified["manifest"] == restored["manifest"] == plan["manifest"]
    assert (out / ".bin/example").read_bytes() == cli.read_bytes()
    assert repo.snapshot().read("keep") == b"existing workspace"
    print("Verified", copied["commit"])
PY
```

The [local helper](../scripts/astra_folder.py) also accepts one request object on standard input with `--store /absolute/existing/store --json`. Use `--private-root /absolute/private/directory` for each extra directory to protect. Its newline-delimited replies contain `progress` records and a final `result` or a sanitized `error`. Progress counts logical files and bytes processed in each phase. Cloud operations use the R2 helper's authenticated session.

## Measurements and tests

One Apple Silicon Mac run used 200 synthetic scoped packages, 10,000 distinct 4 KiB files, 203 directories and 200 executable links. The source contained 40,960,000 regular-file bytes. Generation time is excluded. Each run made **10 pack writes, 41 metadata page writes, one commit write and one conditional branch update**. Both verification and restore issued exactly 10 pack reads each. The measurements use a local disk and a loopback emulator. Real R2 latency, egress and service behavior require a separate test.

| Backend | Python | Plan | Import | Verify | Restore |
| --- | --- | ---: | ---: | ---: | ---: |
| Local directory | 3.12.8 | 0.410 s | 0.764 s | 0.527 s | 2.624 s |
| Moto S3 on loopback | 3.14.0 | 0.398 s | 0.923 s | 0.594 s | 3.072 s |

```sh
python3 -IB tests/test_astra_folder.py
python3 -IB tests/folder_benchmark.py
uv run --isolated --with 'boto3==1.45.8' --with 'moto[server]==5.2.7' \
  python -IB tests/test_astra_folder.py
uv run --isolated --with 'boto3==1.45.8' --with 'moto[server]==5.2.7' \
  python -IB tests/folder_benchmark.py --s3
```

With Node and npm available, the suite packs a local scoped dependency, installs it offline without lifecycle scripts, restores the resulting `node_modules` and invokes both its executable and `require()`. With `DRIFT_BIN` set to a current native Blood binary, the suite also verifies the imported history and checks out the package through the native engine.

## Native Linux interoperability

[The native lab](../tests/native_folder_lab.py) builds 200 synthetic scoped package tarballs, each with 50 distinct 4 KiB files. npm installs them offline with lifecycle scripts disabled. The installed folder includes npm's hidden lockfile and a generated 1 MiB asset for testing frame verification. The lab checks raw link targets and file modes independently, loads every package with Node and runs a restored `.bin` executable. It checks branch conflicts and existing destinations and deliberately corrupts a pack inside each disposable store to ensure both readers reject it.

Run from a checkout on Linux with Blood, Python 3.10+, Node and npm installed. The lab uses temporary directories, an isolated npm cache and fresh local stores. It does not mount a drive or use bucket credentials.

```sh
BLOOD_CPU=generic blood build --release -o drift
python3 -IB tests/native_folder_lab.py ./drift --runs 3
```

At revision `71baa86f`, a shared x86-64 Boat guest ran Blood 0.0.25, Python 3.12.3, Node 24.22.1 and npm 11.19.1. The npm tree contained **10,002 files, 403 directories, 200 symlinks and 42,069,465 logical bytes**. A second Linux installation and a separate Apple Silicon installation with npm 11.6.2 reproduced the same directory digest (`690a1d14…`) and manifest (`99033f36…`). Each timed operation ran three times. The application cache was cold, and the kernel page cache was left alone.

| Operation on guest-local storage | Median | Range |
| --- | ---: | ---: |
| Python plan | 0.248 s | 0.246–0.311 s |
| Python import into an existing branch | 0.712 s | 0.677–0.726 s |
| Blood verify both commits after Python import | 0.065 s | 0.064–0.073 s |
| Blood checkout of that complete workspace | 0.206 s | 0.205–0.211 s |
| Blood push of the complete source tree | 0.242 s | 0.241–0.267 s |
| Blood verify both commits after push | 0.072 s | 0.066–0.078 s |
| Python verify of the Blood-captured folder against local npm files | 0.698 s | 0.607–0.822 s |
| Python readback, fsync and restore of that folder | 5.867 s | 2.596–8.429 s |

The Python importer wrote 11 packs, 41 pages, one commit and one conditional ref update. Its verifier and restorer each read 11 packs. The full-tree `push` includes the surrounding workspace, while the Python import adds one reviewed subtree. The Python restore also reads back and syncs each file before publishing the recovered folder. These steps do different work. Timings exclude package generation, npm installation, deliberate failure cases and Node smoke checks.

### Native folder commands

To require both new commands in the same offline lab, run `python3 -IB tests/native_folder_lab.py ./drift --runs 3 --native-folders`. This also checks that a stale base, an occupied path and a link escaping the selected folder cannot publish. The verifier must reject a damaged origin, a changed byte, a changed executable bit and a retargeted symlink.

Three trials of revision `dac16fa` on the same guest used the same 42,069,465-byte npm tree and a new local store per trial. Blood's `import` adds one new directory at an explicit branch head. The Mac helper's Python import additionally checks the previously reviewed manifest.

| Blood operation | Median | Range |
| --- | ---: | ---: |
| Import a new `Projects/node_modules` subtree | 0.3614 s | 0.3511–0.3623 s |
| Verify that subtree against the original local installation | 0.1935 s | 0.1857–0.2022 s |
| Verify the Python-imported subtree | 0.1867 s | 0.1827–0.2276 s |
| Verify only `@astra-lab/pkg-00000` in the Python import | 0.0061 s | 0.0060–0.0104 s |

The full native verifier read 11 pack spans totaling 42,069,465 bytes. The single-package check read one span totaling 1,253,376 bytes. The lab computed physical coverage independently from the stored locators. These figures exclude metadata reads and make no claim about network latency.
