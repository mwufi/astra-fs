# Give an agent one package and a local Git history

Run the default example offline from the repository root with a built `./drift`, Python 3.11+ and Git 2.28+. It creates a disposable local Astra store, selects two regular files from `packages/weather` and leaves a 2 MiB file in the store. Each new task needs an absent destination under a trusted parent.

```sh
lab=$(mktemp -d)
demo=examples/agent-worktree/demo.py
python3 -IB "$demo" demo "$lab/sunny"
./drift --store "$lab/sunny/store" cat main packages/weather/forecast.txt
```

The demo prints JSON with `status` set to `published`. The last command prints `Sunny`. The script ignores inherited Astra and Git settings. Pass `--bin /path/to/drift` to select another trusted build.

## Let the agent make the edit

```sh
job="$lab/manual"
python3 -IB "$demo" start "$job"
task_git() {
    git -C "$job/work" --git-dir="$job/private/repo.git" --work-tree="$job/work" \
        -c user.name=Agent -c user.email=agent@example.invalid "$@"
}
printf 'Windy\n' > "$job/work/packages/weather/forecast.txt"
task_git diff
task_git add -- packages/weather/forecast.txt
task_git commit -m 'Update the forecast'
python3 -IB "$demo" publish "$job"
```

- `work/` holds the selected files. Use the explicit Git paths above so Git never discovers an enclosing repository.
- `private/repo.git/` holds the local objects, index and refs. The agent can commit without accessing Astra. This Git history starts at the exported package.
- `private/manifest.json` records the original Astra pin, initial Git commit, exact inputs, allowed edit, limits and measured reads. Keep the manifest and store under coordinator control. This single-user demonstration assumes trusted local state and provides no isolation between processes running as the same user.

Publication requires a clean worktree and a committed change to the forecast alone. The script exports that Git blob to a private temporary file and runs `drift replace` with the saved `--base`. Never push a partial checkout as a complete snapshot. Omitted files would be deleted.

## Merge a second task locally

Use `lab` and `demo` from the first example. Both tasks start from the same Astra pin. The first checks Git object integrity and publishes the committed forecast to `main`. The second uses `drift replace` on a fork called `second`. The demo previews a merge scoped to the second task’s file and reuses the exact commit IDs and scope on success.

```sh
python3 -IB "$demo" demo "$lab/join" --merge readme
./drift --store "$lab/join/store" cat main packages/weather/README.md
python3 -IB "$demo" demo "$lab/clash" --merge forecast || test "$?" = 3
./drift --store "$lab/clash/store" cat main packages/weather/forecast.txt
./drift --store "$lab/clash/store" cat second packages/weather/forecast.txt
```

The first run returns `merged`. Astra keeps `Sunny` and adds `Forecasts update daily.` The local Git checkout stays at its own commit. The second run exits 3 and names the collision in `preview.conflicts`. Both versions remain available for review, `Sunny` on `main` and `Rain` on `second`. Git checks cover object integrity and the permitted file change. This demo uses no signature keys.

## Try a competing writer and a tight budget

```sh
python3 -IB "$demo" demo "$lab/race" --peer || test "$?" = 3
./drift --store "$lab/race/store" cat main packages/weather/forecast.txt
cat "$lab/race/work/packages/weather/forecast.txt"
python3 -IB "$demo" start "$lab/small" --max-get-bytes 1 || test "$?" = 3
test ! -e "$lab/small/work"
```

The peer wins with `Rain`. The rejected agent commit still contains `Sunny`. Any branch advance can cause `conflict`, even an unrelated edit. Review the new pin and reapply the change in a fresh task. Retrying the old task keeps its original base.

The [planner](../../docs/CHECKOUT-PLAN.md) checks the complete list of package files and enforces a cold checkout limit of 1,024 logical bytes, three GETs and 1,024 GET bytes. The one-byte limit returns `rejected` before checkout or Git initialization. Both rejection and conflict exit 3. Other errors exit 1 or 2.

On Linux at `ff9e879`, planning read 606 metadata bytes in two GETs. Checkout read 636 bytes in three GETs, including 30 file bytes. Together they read 1,242 bytes in five GETs. Planning and later publication are separate from the checkout limits. These are logical engine counters.

Run `python3 -IB tests/test_agent_worktree.py ./drift` to check the budget boundary, Git history, omitted asset, binary edit, conflict and rejection of links or additional changes.

## Plan a sparse worktree without checking out files

Use [plan.py](plan.py) with a trusted local Astra store, a local Git directory and independently approved full commit IDs. The Git index must exactly match the pinned Git tree. Set the variables below to the local paths and pins for your project. The example selects a nested package and requires a tracked root README.

```sh
python3 -IB examples/agent-worktree/plan.py --bin "$DRIFT_BIN" \
  --store "$STORE" --pin "$ASTRA_PIN" --git-dir "$GIT_META" --git-pin "$GIT_PIN" \
  --include apps/team/weather --require-root README.md \
  --max-logical-bytes 33554432 --max-get-bytes 25165824 --max-gets 64
```

Repeat `--include DIR` for more cones and `--require-root FILE` for more required files. Git includes every tracked root file and the files directly in each ancestor directory. Pass `--index FILE` to use an external index instead of `$GIT_META/index`. A private temporary directory holds copies of the indexes, Git trees and Astra metadata. The planner never takes a worktree destination or stages, checks out or publishes files.

- Exit 0 returns `preview`. The sorted regular-file `paths` agree across Git's cone rules and the Astra index. This checks names only across systems. Verify contents separately before trusting a clean Git status.
- Exit 3 returns `rejected` with the inclusive limits exceeded. Exit 4 returns `partial` for a regular-file subset. Inspect `skipped` for excluded Git symlinks and submodules. A budget rejection takes precedence. Invalid pins, staged changes, unmatched files or an unexpected Astra link fail with exit 1 or 2.
- `logical_bytes` counts output. `cold_total` estimates GETs and bytes for one uncached checkout using one `--only` per exact path. The [checkout planner](../../scripts/checkout_plan.py) supplies the pack calculation. `planning` counts separate metadata reads, including a complete Astra index scan to detect extra files. These reads also occur on budget rejection.

Use drift 0.7.1 or 0.7.2 and Git with `sparse-checkout check-rules` (tested on 2.54.0). The command accepts up to 128 directories and 128 KiB of exact checkout arguments. It rejects Git indexes over 64 MiB combined or a metadata report over 64 MiB. Run `python3 -IB tests/test_worktree_plan.py "$DRIFT_BIN"` for the offline checks.

## Use a private session for an existing package

With `--r2`, **start reads an existing workspace**. Use an existing test workspace with two ordinary files named `packages/weather/README.md` and `packages/weather/forecast.txt` on `main`. These exact paths are the example's allowlist. The remote mode never seeds a store or discovers files by listing a bucket. Use the [private grant setup](../../docs/PRIVATE-R2.md#give-a-trusted-worker-one-command) for the pinned SDK, profile ID and SSH piping instructions.

On a trusted Mac, use the shell variables and `task_git` function above. Set `profile` to the saved profile ID. Stop if any step fails. For an agent on another host, keep the grant issuer on the Mac and pipe each grant through verified SSH to its corresponding command on the worker.

```sh
grant="/Applications/Astra FS.app/Contents/Helpers/astra-grant"
job="$lab/private-session"
"$grant" "$profile" | .venv/bin/python -IB "$demo" start "$job" --r2 --max-gets 4
printf 'Light rain\n' > "$job/work/packages/weather/forecast.txt"
task_git diff
task_git add -- packages/weather/forecast.txt
task_git commit -m 'Revise forecast'
"$grant" "$profile" --write | .venv/bin/python -IB "$demo" publish "$job" --r2
```

Each phase consumes a fresh temporary grant from stdin. The example uses the [grant parser](../../scripts/astra_r2.py) and the [private socket](../../mac/Local/r2_native.py). The initial head lookup selects the pin. The planner and native checkout share one read session. Git runs outside the session. The manifest stores a fingerprint of the endpoint, bucket and prefix so publication can reject a different destination before contacting it. The native client sees the workspace URI and a local socket. Credentials stay in the Python process. Keep tracing disabled and use a trusted CLI and checkout. A direct write grant still covers the entire prefix. Use a separate trust boundary for data the worker must never read.

**Budget the phases separately.** In the Linux fixture the initial session used six S3 GETs totaling 1,306 response bytes. The only payload request was `bytes=0-29`. A one-byte checkout limit still allowed the first three metadata GETs.

| Phase | GETs | GET bytes | PUTs |
| --- | ---: | ---: | ---: |
| Resolve `main` once | 1 | 64 | 0 |
| Plan at that pin | 2 | 606 | 0 |
| Check out the two files | 3 | 636 | 0 |
| Publish a five-byte edit | 4 | 734 | 4 conditional |
| Reject the already stale writer | 1 | 64 | 0 |

A fresh checkout needed **four GETs** because replacement split the files between packs. Review `cold_total` on rejection before choosing a new destination and adjusting `--max-gets` or `--max-get-bytes`. The fixed output limit remains 1,024 bytes. Larger indexes, other layouts, later races and transfer overhead change the cost.

Run `DRIFT_TEST_MOTO=1 python3 -IB tests/test_agent_worktree_s3.py ./drift` with Moto and boto3 (tested with 5.2.7 and 1.45.8). The test routes SDK requests to in-memory Moto and simulates prefix and read-only restrictions. It checks signed request paths, response sizes, conditionals, rejected grants and competing edits. It does not test a live issuer, token expiry, provider enforcement or network recovery. If a publication response is lost, inspect the branch before retrying.
