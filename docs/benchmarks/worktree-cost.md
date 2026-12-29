# Switching packages in a local Git worktree

A cold checkout of one package read **112,224 bytes**, 2.15% of a full Astra checkout. Returning to it read **zero bytes from the store**. Git still took 75.5 ms to change the sparse paths, more than twice the 28.5 ms it took Astra to restore the cached files. Grouping edits by package can avoid that repeated Git work.

Run the [benchmark](../../examples/agent-worktree/bench.py) from the repository root with `DRIFT_BIN` set to a trusted local binary. It prints JSON with every sample and deletes its temporary files.

```sh
python3 -IB examples/agent-worktree/bench.py "$DRIFT_BIN" --trials 5
```

The fixture has 64 packages with 80 TypeScript files and one manifest each, plus a root `.gitignore`. Each selection restores 82 files (77,711 bytes). The full snapshot has 5,185 files (4,972,622 bytes).

## Store costs

| Command | Median ms | GETs | GET bytes | PUTs | PUT bytes | Cache hits |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Open pkg03, empty cache | 56.5 | 4 | 112,224 | 0 | 0 | 0 |
| Switch to pkg51, same cache | 42.3 | 2 | 121,808 | 0 | 0 | 3 |
| Return to pkg03, same cache | 28.5 | 0 | 0 | 0 | 0 | 84 |
| Publish one committed file without cache | 50.2 | 3 | 34,577 | 4 | 35,736 | 0 |
| Reject stale replacement | 3.6 | — | — | — | — | — |
| Restore pkg03 at new tip, same cache | 30.2 | 3 | 35,672 | 0 | 0 | 81 |
| Full original pin, separate empty cache | 1,494.4 | 22 | 5,210,176 | 0 | 0 | 0 |

Successful commands reported identical logical `drift --stats` counts in all five trials. These include metadata. The conflict exit omits counters. Each checkout writes a fresh destination. Cold means an empty Astra cache. OS caches stayed intact. The store ran locally with no network traffic. Physical I/O and Git byte counts were unmeasured.

## Git costs and checks

| Package | Set cone ms | First clean status ms | Repeat clean status ms |
| --- | ---: | ---: | ---: |
| Open pkg03 | 74.9 | 16.1 | 13.7 |
| Switch to pkg51 | 72.7 | 18.1 | 13.1 |
| Return to pkg03 | 75.5 | 18.9 | 13.6 |

Each trial uses an external Git directory with a fresh full index. A local `git clone --shared --bare` gives it access to the full synthetic history. The driver moves the verified Astra package into the worktree before `git sparse-checkout set --cone`. It checks all 5,185 index flags, selected file identities and modification times, and the absence of `.git` and sibling packages in the worktree. An ignored `node_modules` marker remains local and intact. The initial Astra snapshot predates that marker.

Changing one byte in the 971-byte `packages/pkg03/src/m17.ts` produced exactly one modified path in `git status --porcelain=v1 --untracked-files=all` (13.3 ms). Staging took 15.6 ms, committing 26.4 ms and checking clean status 16.2 ms. The driver extracted the committed blob (12.0 ms) and ran `drift replace --base` on a trial branch. A second payload using the stale pin exited 3. The branch retained the first edit, the Astra diff contained only that file, and `main` stayed pinned. The new checkout matched every expected byte and Git status stayed clean (15.6 ms).

Times are per-command wall-clock medians including process startup. They exclude fixture and branch setup, cloning, Python moves and validation. The run used macOS arm64, Python 3.12.8, Apple Git 2.54.0 and Astra FS 0.7.1 (drift SHA-256 `2916b151ce5414cb28a3ed6b096649f6b8ece0e255b8057e3996e5c592e2af2d`).
