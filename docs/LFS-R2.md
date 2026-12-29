# Git LFS with a temporary Astra R2 grant

Use a trusted Git worktree with LFS pointers, an existing Git remote and a [private Astra workspace](PRIVATE-R2.md) with an initialized `main`. Install Git, Git LFS, a matching Blood `drift`, the executable `scripts/astra-lfs` adapter and the [pinned SDK](../mac/Local/r2-requirements.txt) in the launcher's Python environment. The launcher checks the existing head before running Git. It never initializes a prefix.

From an Astra checkout on the Mac, pipe one fresh grant into each command. Substitute your saved profile ID and trusted checkout root. Keep shell tracing off.

```sh
grant="/Applications/Astra FS.app/Contents/Helpers/astra-grant"
profile="PROFILE_ID"
repo="/path/to/Trusted Project"

"$grant" "$profile" | .venv/bin/python3 -IB scripts/astra_lfs_r2.py --repo "$repo" -- fetch origin HEAD
"$grant" "$profile" | .venv/bin/python3 -IB scripts/astra_lfs_r2.py --repo "$repo" -- pull origin
"$grant" "$profile" --write | .venv/bin/python3 -IB scripts/astra_lfs_r2.py --repo "$repo" -- push origin HEAD
```

A trusted agent can consume the same pipe over SSH without a terminal.

```sh
"$grant" "$profile" | ssh -T "$worker" 'cd astra-fs && .venv/bin/python3 -IB scripts/astra_lfs_r2.py --repo "/work/Trusted Project" -- fetch origin HEAD'
```

* `fetch [REMOTE [REF ...]]` populates the local LFS cache. `pull [REMOTE]` also checks out available files. `push REMOTE [REF ...]` uploads LFS objects. Publish Git refs separately. The wrapper accepts ordinary remote and ref names and rejects LFS flags and other actions.
* Specify `--bin PATH`, `--git PATH` or `--git-lfs PATH` before `--` to override the checkout's `drift`, `/usr/bin/git` or Git LFS in a standard installation directory. Use trusted executable paths. The tools, worktree root and its `.git` entry must belong to you or root and disallow world writes.
* Trust the repository, local configuration, parent directories and other processes under this account. A write grant authorizes writes across its workspace prefix. Use the default read grant for downloads. Never save or log grant output.
* The [launcher](../scripts/astra_lfs_r2.py) keeps credentials in the SDK process. The transfer receives `DRIFT_BIN`, `ASTRA_LFS_STORE` and a [private socket](R2-NATIVE.md) for storage. Git configuration overrides last one command. Git LFS can still update its own cache and repository format marker. The launcher suppresses child diagnostics and returns nonzero on failure. Check remote state before retrying an interrupted push.

Run `python3 -IB tests/test_lfs_r2.py -v` for a fake SDK and synthetic adapter. With Git and Git LFS installed the test also transfers a fixture in a temporary repository. It needs no account or Keychain access.
