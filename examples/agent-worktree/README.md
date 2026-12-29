# Give an agent one package and a local Git history

Run this example offline from the repository root with a built `./drift`, Python 3.11+ and Git 2.28+. It creates a disposable local Astra store, selects two regular files from `packages/weather` and leaves a 2 MiB file in the store. Each new task needs an absent destination under a trusted parent.

```sh
lab=$(mktemp -d)
demo=examples/agent-worktree/demo.py
python3 -IB "$demo" demo "$lab/sunny"
./drift --store "$lab/sunny/store" cat main packages/weather/forecast.txt
```

The first command that runs Python prints JSON with `status` set to `published`. The last command prints `Sunny`. The script ignores inherited Astra and Git settings. Pass `--bin /path/to/drift` to select another trusted build.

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
