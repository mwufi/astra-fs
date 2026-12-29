# The Blood engine on Apple Silicon

**The `drift` CLI builds and runs natively on arm64 macOS.** The local
[branch and merge demo](../scripts/demo.sh) and [batch edits](APPLY.md) work on
Apple Silicon. The [desktop build](MAC-BUILD.md) can bundle this engine for the local workspace and private R2.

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

The probe fails on a pin mismatch, a failed build or test, a broken demo,
branch aliasing, a cold read after prefetch, or a partial deep checkout.
Both invocations require all checks. Existing builds can continue to pass
`--strict`. Use `--emit-binary /absolute/new/path` to keep a verified binary.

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
on macOS 14. A build with the bundled CLI requires macOS 15 or newer.
Intel and universal packaging, Developer ID signing and notarization remain
outside this local test. See the [Mac guide](MAC.md) for Finder integration.

## Branch spelling and portable file access

On case-insensitive volumes, `drift head MAIN` used to silently open `main`.
The [local store](../store/store.blood) now checks the spelling of an existing
reference before returning it and again under the publication lock. A different
spelling returns a conflict. Case-sensitive volumes support both names.
[The branch tests](../tests/test_branch_case.py) cover reads, edits, forks and
racing writers. R2 key matching is independent of the local volume.

[Batch edits](../apply.blood), the [cache](CACHE.md) and [checkout](../read.blood)
use directory-relative operations to avoid depending on Linux procfs or
constructing a full destination path in one system call. The Mac check writes
a replacement and a symlink, prefetches a snapshot, requires zero origin GETs on
the next read and checks a restored path longer than Darwin's 1,023-byte limit.
A single symlink target still has a platform limit. On the tested volume 1,023
bytes worked and 1,024 bytes returned `ENAMETOOLONG`. Restoring a longer link
can fail even when its snapshot verifies.

For CLI coverage, point `DRIFT_BIN` at the verified binary and run
`python3 -IB tests/test_branch_case.py`, `python3 -IB tests/test_cache.py` and
`python3 -IB tests/test_native_package_links.py` from the checkout root.
