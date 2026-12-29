# The Blood engine on Apple Silicon

**The `drift` CLI builds and runs natively on arm64 macOS.** The local
[branch and merge demo](../scripts/demo.sh) and [batch edits](APPLY.md) work on
Apple Silicon. The [desktop build](MAC-BUILD.md) uses its own workspace runtime.

## Reproduce the check

Use a trusted Git checkout on Apple Silicon with macOS 15 or newer and Xcode's
developer tools selected. The probe uses Apple's Clang, SDK, `lipo`, `vtool`,
`otool` and `codesign`. No Blood installation, Python environment, mount,
gateway or storage credentials are needed.

```sh
scripts/check-blood-mac.sh
scripts/check-blood-mac.sh --strict
```

The [probe](../scripts/check-blood-mac.sh) downloads the pinned 130 MiB compiler
archive over HTTPS. For an offline run, pass `--archive /path/to/blood-0.0.25-macos-arm64.tar.gz`
to either command. It checks the SHA-256 before extraction and verifies the
compiler signatures and architecture before execution. It copies the current
contents of Git-tracked Blood files and the demo into a private directory under
`/private/tmp`. Stage any new source files first. The compiler home, cache, CLI,
fixtures and local store are temporary. The probe clears inherited build and
storage settings and removes the directory on exit.

The default check fails on a pin mismatch, a failed build or test, a broken
demo, unexpected errors or inconsistent results. It reports recognized filesystem
gaps as `LIMIT` lines. **Use `--strict` to require those checks to pass too.**
On the tested volume the default run exited 0 and strict mode exited 1.

## Toolchain evidence

[package.blood](../package.blood) pins Blood 0.0.25. The [immutable release](https://github.com/anomalyco/blood/releases/tag/v0.0.25)
and [Blood changelog](https://blood-lang.org/changelog) agree on the macOS arm64
asset. GitHub's signed release attestation was verified when establishing the pin.

```text
blood-0.0.25-macos-arm64.tar.gz
SHA-256  d480f13c805a11a829297fd5dcc9cb0cef71fbcbbacae87725dd3edaabdbe566
Source   427981f4d5a53da52eaa1f70b75170bd23c2de46
```

To independently repeat the attestation check with an authenticated GitHub CLI,
run the following beside a saved archive. The probe itself uses the fixed digest.
The [release workflow](https://github.com/anomalyco/blood/blob/v0.0.25/.github/workflows/compiler-release.yml#L1223-L1238)
uses ad hoc macOS signatures. These verify file integrity and carry no Developer ID.

```sh
gh release verify-asset v0.0.25 blood-0.0.25-macos-arm64.tar.gz --repo anomalyco/blood
```

The probe uses the [Linux lab's](../scripts/boat-test.sh) release and native test
settings with the compiler's explicit [macOS target](https://github.com/anomalyco/blood/blob/v0.0.25/compiler/codegen/target_profile.blood#L416-L419).
It checks the package pin separately and sets `BLOOD_TOOLCHAIN=local` to prevent
automatic toolchain selection. Blood requires its cache outside the source checkout.

```sh
export BLOOD_CPU=generic
blood check
blood test --release --engine native
blood build --release --target macos-arm64 -o drift
```

On macOS 27.3.1 arm64 with Apple Clang 21.0.0 and SDK 27.3, the host-default
build and the explicit target both produced an arm64 Mach-O. `otool -L` listed
only `/usr/lib/libSystem.B.dylib`. The demo compiled the edited C program,
returned 42 and verified both the original and merged revisions.

`vtool -show-build` reported a minimum OS of 15.0 for the compiler and default
CLI. In separate builds, setting `MACOSX_DEPLOYMENT_TARGET=14.4` produced a
14.4 minimum, while `14.0` fell back to 15.0, consistent with
[Blood's defaults](https://github.com/anomalyco/blood/blob/v0.0.25/docs/blood-defaults.md#macos-version).
Both variants ran the demo on the same Mac. Neither establishes runtime support
on macOS 14 or coverage of the [app's 14.0 minimum](../mac/Packaging/Info.plist).
Intel, universal packaging, signing for distribution and Finder integration remain untested.

## Portable batch edits

[`apply`](../apply.blood) now reads the manifest and each payload relative to
the open bundle directory with Blood's [`openat`](https://github.com/anomalyco/blood/blob/v0.0.25/std/os/fd.blood#L458-L463).
The Mac probe requires a nested replacement and a declared symlink to survive
checkout. It still reported branch aliasing, disk cache and path length limits
on the test volume.

| Suite with the directory-relative implementation | macOS arm64 | Linux |
| --- | ---: | ---: |
| Native Blood tests | 25/25 | 25/25 |
| [Batch edits](../tests/test_apply.py) | 8/10 | 10/10 |
| [Package links](../tests/test_native_package_links.py) | 5/5 | 5/5 |

Both Mac failures occurred at **checkout** after successful publication and
verification. One destination exceeded the system path limit. The other used
a 4,095-byte symlink target. A direct symlink creation on the same volume
accepted 1,023 bytes and failed with `ENAMETOOLONG` at 1,024. A 4,095-byte
input path with 64 components worked on both platforms.

## Portable disk cache

The [cache](CACHE.md) keeps the directory lock and uses the open descriptor
for verification, eviction, staging and atomic rename. The cache port on
`2bc65c5` passed all 44 native Blood tests, 11 cache CLI tests and eight
portable checkout tests on macOS 27.3.1 arm64 and Linux. On both platforms,
after prefetching a single-file snapshot and moving the store aside, a pinned
`cat` returned the original bytes with three cache hits and zero GETs.
`cache --limit 0` then removed all three objects.

The Mac probe's cache and deep checkout checks passed. The branch case
check still reported aliasing on the tested volume.

## Initial filesystem results at `b22cbd2`

These measurements predate the batch edit fix. All 24 original Blood tests passed.

| Probe | Observed behavior | Implication |
| --- | --- | --- |
| Branch case | After creating `main`, `head MAIN` returned its ID on this case-insensitive volume. | [Local refs](../store/store.blood) map branch names directly to filenames. Names differing only by case cannot be independent here. |
| Batch edits | A valid [`apply`](../apply.blood) replacement failed opening `/proc/self/fd/3/ops.json`. The head stayed unchanged. | Both manifest and source traversal require Linux procfs. The demo uses `replace`, which works independently. |
| Disk cache | `prefetch` succeeded. A pinned `cat` returned the correct bytes with three origin GETs and zero cache hits. `cache` failed at `/proc/self/fd/3/.`. | The original cache depended on procfs. The [portable cache](#portable-disk-cache) resolves this limitation. |
| Deep checkout | Four 225-byte components fit under a short source prefix. A longer destination produced `File name too long` and left no checkout. | `getconf PATH_MAX /private/tmp` reported 1024. [Checkout](../read.blood) splits only above 4095 bytes and then uses procfs. Count the destination prefix too. |

Separate local runs with Python 3.12.8 and `DRIFT_BIN` pointing to the native
CLI gave the following results. Counts are by test method. Some invalid-input
`apply` tests can pass on the earlier manifest-open failure.

| Command after `python3 -IB` | Passed | Failed or errored | Skipped |
| --- | ---: | ---: | ---: |
| [tests/compat.py](../tests/compat.py) | 7 | 2 | 0 |
| [tests/test_promote.py](../tests/test_promote.py) | 5 | 0 | 0 |
| [tests/test_apply.py](../tests/test_apply.py) | 3 | 5 | 0 |
| [tests/test_cache.py](../tests/test_cache.py) | 0 | 9 | 0 |
| [tests/test_sparse.py](../tests/test_sparse.py) | 2 | 3 | 1 |
| [tests/test_selection.py](../tests/test_selection.py) | 2 | 2 | 0 |

The two-way v1 codec round trip, executable mode and timestamp restoration,
stale-writer race and cold sparse reads passed. Cache-dependent assertions
failed across suites. The skipped test requires Linux inotify.

For a portable implementation, Blood 0.0.25 exposes [directory-relative operations](https://github.com/anomalyco/blood/blob/v0.0.25/std/os/fd/dir.blood)
including `open_dir_at_nofollow`, `open_at_bytes` and `rename_at_bytes`.
Keep each directory pinned during traversal and explicitly request no-follow
and nonblocking flags for file opens. Preserve the cache lock and atomic
publication through the directory descriptor. Local refs also need a policy for
case collisions before hosting shared branches on a case-insensitive volume.
