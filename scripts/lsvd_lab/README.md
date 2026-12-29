# Checking the Boat publication experiments

See the [benchmark contract](../../docs/LSVD-BENCHMARK.md) for the LSVD revision, cache policy and durability boundary. The files below cover one Linux guest with local object directories. R2 and power-loss behavior remain outside this experiment.

| Astra builds | Baseline and candidate | Rotating comparison |
| --- | --- | --- |
| Read ranges, journal and packed updates | [25aa1a1 → 54f042e](../../docs/benchmarks/lsvd-paired-54f042e.svg) | [Alongside 3a2eb62 and LSVD](../../docs/benchmarks/lsvd-alternating-3a2eb62.svg) |
| Parallel staging prototype | [54f042e → 3a2eb62](../../docs/benchmarks/lsvd-paired-3a2eb62.svg) | [Paired differences](../../docs/benchmarks/lsvd-alternating-3a2eb62.json) |
| Patch receipt and settlement | [f1600dd → 45ef7a9](../../docs/benchmarks/lsvd-paired-45ef7a9.svg) | [Alongside 54f042e and LSVD](../../docs/benchmarks/lsvd-alternating-45ef7a9.svg) |

In the rotating comparison, patch receipts cut the median paired completion time by 3.19 ms at 4 KiB and 3.22 ms at 16 KiB. The new build finished faster in 58 of 64 comparisons against its baseline. LSVD finished faster than the new build in 63 of 64. The parallel staging prototype's intervals spanned zero at both sizes.

The [ed66df8 smoke check](../../docs/benchmarks/lsvd-sync-ed66df8.json) verified both mounted engines after the Linux directory cache change. It covered 64 individual publications on each engine, followed by an independent image check. Treat it as a compatibility check with one execution order.

## What the comparisons mean

Each full matrix compares two Astra revisions and the same LSVD library. The 128-call batches use all six engine orders. The separate one-write runs swap the two Astra builds, with LSVD first both times. A build can look faster in one order and slower in the other as the VM changes speed. Keep the two distributions separate.

The supplemental experiment rotates three Astra revisions and LSVD **after each address**. All four have independent stores and empty client caches at mount. Only one application issues a request at a time. Each edit includes a complete `pwrite`, lab `fsync` with forced publication, then `syncfs` on the guest filesystem. Timers exclude the readback and storage accounting. After all 64 edits, the probe copies every object store before closing any writer. Fresh clients verify all four 64 MiB images without the writers’ journals or caches.

The address order matches the single-write probe. Within every four addresses, a randomized Williams square gives each engine every position once. Each ordered pair of distinct engines occurs once as adjacent calls at the same address. The summary subtracts completion times at each matching address before taking the median. Negative changes favor the newer build. The exploratory 95% percentile interval resamples eight whole four-address blocks with replacement 20,000 times per size using seed 4531. These intervals describe this guest trace. Independent machines would be needed for a broader claim.

The Linux adapter began requiring block counts and timestamps after the prototype. The recorded third matrix and second supplemental run include those two fields in the LSVD image's `getattr` response. The harness SHA-256 changed from `84f42763…` to `dcb78cce…`. The timed paths and LSVD binary stayed the same. A fresh run uses the updated adapter throughout.

## Verify the published evidence offline

Use Python 3.10 or newer from the repository root. No account or guest is needed.

```sh
python3 -IB tests/test_lsvd_lab.py
python3 -IB tests/test_lsvd_alternating.py
lab=scripts/lsvd_lab
d=docs/benchmarks/lsvd
out=$(mktemp -d)
python3 "$lab/sync_report.py" "$d-sync-ed66df8.json"
for id in 54f042e 3a2eb62 45ef7a9
do
  python3 "$lab/paired_plot.py" --sync "$d-sync-$id.json" \
    --reverse "$d-sync-$id-reverse.json" --batch "$d-boat-$id.json" \
    --output "$out/paired-$id.svg"
  cmp "$out/paired-$id.svg" "$d-paired-$id.svg"
done
python3 "$lab/alternating_report.py" "$d-alternating-3a2eb62.json" \
  --previous "$d-boat-54f042e.json" --focus "$d-boat-3a2eb62.json"
python3 "$lab/alternating_report.py" "$d-alternating-45ef7a9.json" \
  --previous "$d-boat-3a2eb62.json" --focus "$d-boat-45ef7a9.json"
for id in 3a2eb62 45ef7a9
do
  python3 "$lab/alternating_plot.py" "$d-alternating-$id.json" "$out/alternating-$id.svg"
  cmp "$out/alternating-$id.svg" "$d-alternating-$id.svg"
done
```

## Recreate the unmerged prototype

The [source patch](prototypes/parallel-staging.patch) contains the complete difference from `54f042e`. When the local object `3a2eb62` is unavailable, the commands below verify the original Git tree and create a local benchmark commit without changing any branch, worktree files or the regular index. Commit and archive IDs will differ because the prototype’s author metadata was omitted.

```sh
set -eu
base=54f042ef5eb6801ecbac3496c78c7435c5478ce5
prototype=3a2eb62c6e6ad36e3346409dcfccffd1f6f0bec7
if ! git cat-file -e "$prototype^{commit}" 2>/dev/null
then
  prototype=$(
    set -eu
    dir=$(mktemp -d)
    trap 'rm -f "$dir/index" "$dir/index.lock" && rmdir "$dir"' EXIT
    export GIT_INDEX_FILE="$dir/index"
    git read-tree "$base"
    git apply --cached --whitespace=error scripts/lsvd_lab/prototypes/parallel-staging.patch
    tree=$(git write-tree)
    test "$tree" = ee6ddf8ba60658ddfcd406fe6bb44bcecc74b9c3
    git -c user.name=Lab -c user.email=lab@example.invalid commit-tree "$tree" \
      -p "$base" -m "Recreate the parallel staging experiment"
  )
fi
```

## Run a new comparison on Boat

The following command **launches one billable disposable guest**. Use the same shell as above with the authenticated CLI from [TEST-LAB.md](../../docs/TEST-LAB.md). The controller runs the three matrices in sequence. After every matrix except the first, it adds the previous baseline to the two current builds and LSVD for one rotating comparison. It verifies the uploaded scripts and executable hashes, writes results under `test-results/astra-*/matrix-*/`, then stops the guest. The guest has a one-hour TTL.

```sh
python3 scripts/lsvd_lab/alternating_boat.py --new --profile \
  --pair 25aa1a1978d78da1a910c7365d769903bf23f129 "$base" \
  --pair "$base" "$prototype" \
  --pair f1600dd47f81c0c191e463c1bd73c1ff95777a53 45ef7a95ea8ca710f9273d073e5080fe4dfbd39d
```
