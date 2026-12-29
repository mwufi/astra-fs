# Store Git LFS objects in Astra

Git keeps commits, tags and small pointers. The [standalone adapter](../scripts/astra-lfs) sends the file bytes to Astra through the native `drift` CLI. Each collaborator needs access to both the Git remote and the same Astra store.

## Try a two-editor round trip

Start at the root of a trusted Astra checkout. Use Bash, Git, Git LFS and Python 3 on a trusted PATH. Use an executable `./drift` with `lfs-put` support or export `DRIFT_BIN` as its absolute path before running this block. On macOS the app can provide `/Applications/Astra FS.app/Contents/Helpers/drift`.

The block creates a temporary private home, a bare Git remote, two worktrees and a separate empty Astra store. It permits only local Git transport and removes the entire demo on exit. The writer selects Astra for individual commands. The second editor saves the adapter settings in the new clone. Both editors upload the objects before updating the Git branch.

```bash
env -i PATH="$PATH" TMPDIR="${TMPDIR:-/tmp}" \
  DRIFT_BIN="${DRIFT_BIN:-$(pwd -P)/drift}" ADAPTER="$(pwd -P)/scripts/astra-lfs" \
  /bin/bash <<'DEMO'
set -euo pipefail
umask 077
test -x "$DRIFT_BIN"
test -x "$ADAPTER"
lab=$(mktemp -d "$TMPDIR/astra-lfs.XXXXXXXX")
lab=$(cd "$lab" && pwd -P)
trap 'rm -rf -- "$lab"' EXIT
cd "$lab"
mkdir home empty "Astra objects"
export HOME="$lab/home" TMPDIR="$lab" GIT_TEMPLATE_DIR="$lab/empty"
export GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null GIT_ATTR_NOSYSTEM=1
export GIT_ALLOW_PROTOCOL=file GIT_TERMINAL_PROMPT=0
# Only this disposable demo uses explicit LFS uploads in place of hooks.
export GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=core.hooksPath GIT_CONFIG_VALUE_0=/dev/null
export GIT_AUTHOR_NAME=Editor GIT_COMMITTER_NAME=Editor
export GIT_AUTHOR_EMAIL=demo@example.invalid GIT_COMMITTER_EMAIL=demo@example.invalid
export ASTRA_LFS_STORE="$lab/Astra objects" ASTRA_LFS_REMOTE=origin
shot="Shots/Take 01.bin"
alt="Extras/Unused.bin"

# Command-only configuration for the writer.
astra_once() {
  git -c lfs.standalonetransferagent=astra \
      -c "lfs.customtransfer.astra.path=$ADAPTER" \
      -c lfs.customtransfer.astra.args= \
      -c lfs.customtransfer.astra.concurrent=false lfs "$@"
}
object_suffix() {
  local oid
  oid=$(git show "HEAD:$1" | sed -n 's/^oid sha256://p')
  [[ $oid =~ ^[0-9a-f]{64}$ ]] || return 1
  printf '%s/%s/%s\n' "${oid:0:2}" "${oid:2:2}" "$oid"
}

git init -q --bare -b main origin.git
git init -q -b main writer
cd writer
git remote add origin "$lab/origin.git"
git lfs install --local --skip-repo
printf '*.bin filter=lfs diff=lfs merge=lfs -text\n' > .gitattributes
mkdir Shots Extras
python3 -IB -c 'import sys; sys.stdout.buffer.write(b"TAKE 01\n" + bytes(range(256))*4096)' > "$shot"
printf 'alternate take\n' > "$alt"
git add .gitattributes "$shot" "$alt"
git commit -qm "Add two takes"
first="lfs/$(object_suffix "$shot")"
astra_once push --all origin
git push origin HEAD:refs/heads/main
pin=$("$DRIFT_BIN" --store "$ASTRA_LFS_STORE" head main)
cd ..

# Clone pointers only. Configure Astra locally in this new clone.
GIT_LFS_SKIP_SMUDGE=1 git clone -q --no-local \
  -c "filter.lfs.process=git-lfs filter-process" -c filter.lfs.required=true \
  "$lab/origin.git" peer
cd peer
git lfs install --local --skip-repo
git config --local lfs.standalonetransferagent astra
git config --local lfs.customtransfer.astra.path "$ADAPTER"
git config --local lfs.customtransfer.astra.concurrent false
git show "HEAD:$shot" | cmp - "$shot"
git lfs pull --include="$shot" origin
cmp "$shot" "../writer/$shot"
git show "HEAD:$alt" | cmp - "$alt"
test ! -e ".git/lfs/objects/$(object_suffix "$alt")"

# Publish a second version from the peer without downloading the alternate.
printf 'second edit\n' >> "$shot"
git add "$shot"
git commit -qm "Revise the selected take"
git lfs push origin HEAD
git push origin HEAD:refs/heads/main
test ! -e ".git/lfs/objects/$(object_suffix "$alt")"
cd ../writer

# Read the old revision, then receive the new Git pointer and its payload.
test "$("$DRIFT_BIN" --store "$ASTRA_LFS_STORE" head main)" != "$pin"
"$DRIFT_BIN" --store "$ASTRA_LFS_STORE" cat "$pin" "$first" | cmp - "$shot"
"$DRIFT_BIN" --store "$ASTRA_LFS_STORE" cat "$pin" "$first" --offset 5 --length 2 > ../range
printf '01' | cmp - ../range
test -z "$(find "$lab/origin.git" -type f -path '*/lfs/objects/*' -print)"
git fetch origin
GIT_LFS_SKIP_SMUDGE=1 git merge --ff-only origin/main
astra_once pull --include="$shot" origin
cmp "$shot" "../peer/$shot"
git lfs fsck
"$DRIFT_BIN" --store "$ASTRA_LFS_STORE" verify main --history
printf 'Verified both versions and the two-byte read.\n'
DEMO
```

Look for `Git LFS fsck OK` and `Verified both versions and the two-byte read.` The peer fetched only the chosen take. The alternate stayed a pointer and never entered the peer’s LFS cache. The bare Git remote received no LFS payloads.

## Choose where the settings live

For a new project, create a private, empty directory (mode `0700`) outside the worktrees, Git remote and `.git/lfs`. Export its absolute path as `ASTRA_LFS_STORE` and the native executable path as `DRIFT_BIN` in each session. The first upload initializes Astra’s `main`. Set `ASTRA_LFS_REMOTE=origin` to restrict the adapter to that Git remote name.

The peer’s three `git config --local` commands persist in that clone’s `.git/config` and apply to all its LFS transfers. Repeat them in each new clone intended to use Astra, with `ADAPTER` set to the trusted absolute path of `scripts/astra-lfs`. For a repository with a working provider, use the writer’s `astra_once` function to select Astra for one command. Keep existing hooks enabled outside the disposable demo.

## Copy existing LFS history without switching providers

1. Create a separate staging clone with `GIT_LFS_SKIP_SMUDGE=1` and the current provider configured. Make sure the branches and tags you need are present locally. Run `git lfs fetch --all origin` through that provider. This ignores fetch filters and can be large. Check the required revisions with `git lfs fsck <ref>`.
2. Set the paths above for a new empty Astra store. Copy the `astra_once` function into the staging shell and run `astra_once push --all origin`. This uploads objects reachable from local refs. This step needs no Git push or history rewrite. The command leaves the existing transfer settings in place.
3. In a second skip-smudge clone with an empty, unshared LFS cache, run `astra_once fetch --all origin`, check the same revisions and run `astra_once pull origin`. Compare files with the originals. Keep the original provider available until collaborators and CI have checked the new store. To end the trial, stop using the function.

For a private R2 workspace with an existing `main`, use the [temporary grant launcher](LFS-R2.md) and its supported commands.

## Full objects and pinned ranges

`git lfs pull --include="Shots/Take 01.bin" origin` selects a path. For each missing object the adapter reads from an Astra `main` pin and checks the complete size and SHA-256 against the Git pointer. The pointer’s object ID determines the logical Astra path `lfs/<first two hex digits>/<next two>/<full ID>`.

For a preview, the example records an Astra commit pin before the second upload. Reading that pin with `drift cat` at offset 5 returns exactly `01` from the old take. Astra may read larger chunks or frames for verification. This range read leaves Git’s LFS cache alone and does not verify the full LFS digest.
