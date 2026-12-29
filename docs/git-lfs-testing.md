# Local Git LFS transfer test

From a checkout containing executable `scripts/astra-lfs`, run the test with Git, Git LFS and a native Astra CLI. The macOS app provides one possible binary.

```sh
DRIFT_BIN="/Applications/Astra FS.app/Contents/Helpers/drift" \
  python3 -IB tests/test_lfs_adapter.py -v
```

The test skips when Git, Git LFS or `DRIFT_BIN` is unavailable. A successful run executes one test. It creates a private temporary Astra store, two disposable working copies, an empty bare Git origin, and a private home. Git can use only the file transport. The test ignores inherited Git configuration, hooks, templates, credentials and remotes. It runs explicit Git LFS transfers separately from Git ref updates.

The installed manual (`git lfs help config`) describes standalone transfer selection. The [custom transfer specification](https://github.com/git-lfs/git-lfs/blob/main/docs/custom-transfers.md) describes communication with the executable. Each test repository sets `lfs.standalonetransferagent=astra`, `lfs.customtransfer.astra.concurrent=false` and `lfs.customtransfer.astra.path` to the absolute executable path. Git LFS 3.8.1 quotes the path when launching the process. The stored value should contain the raw path, including any spaces.

The first editor commits two small binary assets and runs `git lfs push --all origin`. The test checks the contents of a fresh native checkout of Astra branch `main` against the expected SHA-256 object paths and verifies that the bare Git remote has no LFS payloads.

The second editor clones with smudging disabled. A filtered pull must hydrate exactly one asset. The other path must still contain its canonical pointer and its object must be absent from the local LFS cache. After a full pull the editors change separate assets from the same Git revision. Each fetches the other's changes and checks that the working tree changes only on LFS checkout. Both end with clean working trees and passing `git lfs fsck`. A final native checkout must contain all four versions.
