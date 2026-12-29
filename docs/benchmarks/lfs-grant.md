# Filtered Git LFS pulls with a temporary grant

Run from the Astra checkout with Git LFS, the [pinned SDK](../../mac/Local/r2-requirements.txt) and Moto installed.

```sh
DRIFT_TEST_MOTO=1 DRIFT_BIN=/absolute/path/to/drift python3 -IB tests/test_lfs_bulk_grant.py -v
```

The [test](../../tests/test_lfs_bulk_grant.py) pushes three synthetic files through the [grant launcher](../LFS-R2.md) to an initialized Moto bucket. It clones Git pointers with smudging disabled. The pull includes both directories and excludes `Alternate cuts/*`, selecting files of 9,437,201 and 1,048,581 bytes. The 3,145,731-byte alternate remains a pointer, absent from the LFS cache. Its packs receive zero GETs.

One local arm64 macOS run used checkout `70dd438`, the Astra 0.7.2 binary, Git LFS 3.8.1 and Moto 5.2.7.

| LFS cache | Pack GETs | Pack bytes | Metadata GETs | Metadata bytes | Total bytes |
| --- | ---: | ---: | ---: | ---: | ---: |
| Empty | 4 | 10,485,782 | 7 | 9,734 | 10,495,516 |
| Repeat pull | 0 | 0 | 1 | 64 | 64 |

Counts cover signed GET response bodies during each pull. They exclude setup, upload, HTTP headers and Git transport. Each grant checks `refs/main` once. Each missing object adds a ref, commit and page read. The test checks their lengths against the stored snapshot since metadata sizes can vary.

The test runs `git fsck --full --strict`, checks all LFS pointers and verifies both downloaded objects with Git LFS. The SDK serves requests in process through Moto. These measurements describe bytes and request counts only.
