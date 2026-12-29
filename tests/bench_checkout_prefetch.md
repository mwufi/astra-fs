# Native full checkout with two pack GETs in flight

Set `DRIFT_CHECKOUT_PREFETCH=2` in the **child's** environment after entering
`r2_native.transport`. That context clears the ambient environment. Leave it
unset for serial checkout. The option requires the private R2 socket, at least
two unique packs, no disk cache and no `--only` selection. Other commands,
the SDK subprocess and the separate Python folder restore keep their existing behavior.

The metadata connection stays idle during transfer. Two dedicated sockets each
carry at most one GET. Blood verifies and writes one pack in manifest order
before reusing its socket. There is no retry through another transport.

## Replay

Build release executables from `6e3cd06` and `98e80b7` as `baseline` and
`drift`. Omit `--baseline` to compare the default and enabled paths in one build.
The benchmark uses a deterministic v1 fixture and the real private socket.
A local fake SDK delays each pack and optionally shares one link across GETs.

```sh
python3 -IB tests/bench_checkout_prefetch.py ./drift --baseline ./baseline --packs 15 --pack-mib 4 --delay-ms 80 --rounds 3
```

Median native process times in milliseconds include open, metadata, verification
and writes. Each cell shows serial → enabled. Every successful cold run restored
identical bytes with exactly one GET per pack.

| Packs × MiB | Delay | Shared MiB/s | Rounds | macOS arm64 | Linux |
|---|---:|---:|---:|---:|---:|
| 15 × 4 | 80 ms | uncapped | 3 | 1351 → 723 | 1369 → 755 |
| 8 × 1 | 80 ms | 4 | 3 | 2696 → 2088 | 2674 → 2089 |
| 4 × 4 | 80 ms | 4 | 3 | 4360 → 4098 | 4365 → 4105 |
| 6 × 16 | 5 ms | uncapped | 3 | 147 → 109 | 308 → 331 |
| 6 × 16 | 5 ms | uncapped | 7 | 151 → 108 | 236 → 188 |

Use `--link-mib 4` for the capped runs. Overlap helped most with latency.
The shared Linux host showed a slowdown in the initial short-delay run.
These measurements cannot predict the time for a live R2 restore.

For the seven-round run, peak native RSS in MiB was 19.0 → 19.1 on Mac
and 21.8 → 21.8 on Linux. Linux can include the launcher before exec.
Peak helper RSS was 59.0 → 74.5 and 54.0 → 70.0 respectively.
Each sample runs in a fresh helper process.

## Failure and selection checks

- Selecting a header spanning two packs fetched two 4096-byte ranges serially.
  A configured empty cache stayed serial. A warm cache used zero pack GETs.
- Corruption, a short body or a timeout on pack two rolled back the checkout.
  The two-socket path could already have requested pack three.
- Closing the helper during blocked GETs removed the destination. In-flight
  SDK calls can still finish. Abrupt SIGTERM left an incomplete directory on
  both builds. The benchmark removes its scratch output after recording it.
