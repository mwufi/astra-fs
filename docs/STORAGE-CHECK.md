# Check S3 compatibility before deploying Astra

Use the [operator probe](../scripts/astra_storage_check.py) for step 5 of the
[gateway S3 profile](GATEWAY-OPS.md#optional-s3-profile). It uses the gateway's
[S3 adapter](../reference/driftfs/store.py) and a synthetic Astra repository.
It runs without a gateway, Blood binary or FUSE mount.

**This command writes and retains real objects.** Use a dedicated private test
bucket with an equivalent storage policy, a disposable parent prefix and a
short-lived test role. Never give it production access. Only run reviewed code
on a trusted machine. Each invocation uses a fresh child named
`astra-check-` followed by 32 random hex digits. No operation needs another
workspace, an existing branch, a delete or an unconditional write.

## Run with an authorized scratch role

1. Start in a trusted checkout with Python 3.11+ and the reviewed gateway SDK
   environment (`boto3>=1.36,<2`). Set the region and credentials through the
   SDK's normal configuration. Check the effective endpoint. For another
   provider set `AWS_ENDPOINT_URL_S3` to its trusted HTTPS endpoint. HTTP is
   permitted only for a loopback IP during local tests. Keep credentials out of
   URLs, command arguments and logs.
2. Adapt the [example role](../deploy/gateway/s3-role.json) to the test bucket.
   Replace its object prefix `tenant/` with e.g. `astra-ci/astra-check-*/`.
   Allow reads and conditional creates under `commits/`, `pages/`, `packs/`
   and `refs/`. Only refs need conditional updates. Permit listing the generated
   child and ensure a missing object yields HTTP 404. The sample role permits
   listing all names in its bucket, so isolate that bucket. Review denial of
   deletes and unconditional writes separately. The probe never tries them.
3. Substitute the lowercase test bucket name and parent below. Use a nonempty
   parent made of letters, digits, dashes, underscores and single slashes
   between components. Both flags are required before SDK setup.

```sh
python3 -I -B scripts/astra_storage_check.py \
  --s3-scratch s3://YOUR-PRIVATE-TEST-BUCKET/astra-ci --write-scratch
```

## Interpret the result

Exit 0 requires a JSON report with `ok: true` and `step: "complete"`. The probe
checks the following in one child. Its request guard restricts listings to the
exact child with a trailing slash and object operations to the generated keys.

| Step | Required behavior |
| --- | --- |
| `empty_prefix`, `missing_key` | A complete empty listing and an absent `refs/main` returning 404 before the first write. A 403 stops the run. |
| `immutable_puts`, `create_ref`, `duplicate_create` | Create all objects with `If-None-Match: *`. Recreating the ref with different bytes returns 412 and leaves its bytes and ETag unchanged. |
| `byte_range` | HTTP 206 for eight exact bytes crossing the 128 KiB frame boundary, with the expected length and `Content-Range`. |
| `competing_updates`, `stale_update` | Two workers submit different children using the same observed ETag in `If-Match`. One wins and one receives 409 or 412. A later stale update returns 412. The winning bytes and new validator remain readable. |
| `readback`, `inventory` | Verify the base, winner and losing proposal from storage, including full synthetic packs. The final listing matches every expected key and size. |

Exit 1 reports the failed `step`, observed HTTP results when available and a
`run` identifier. Exit 2 indicates invalid arguments. The probe omits bucket,
endpoint, ETags and raw SDK diagnostics. If the result is ambiguous, inspect
the generated child with an authorized test operator before trying a new run.
Each attempt costs requests and storage. A lost response can conceal a write.

`objects_left` and `bytes_left` count current keys and payload bytes from the
final listing. A successful loopback run made 34 requests and retained 10
keys totaling 132,738 bytes. The exact size varies across runs. A versioned
bucket may also retain the previous 64-byte ref
(`previous_ref_bytes`). These figures exclude provider overhead, replicas and
other historical versions. A null count means the final inventory was
unavailable. After interruption, partial writes may remain. Apply a separate
retention policy to the scratch area, including old versions as appropriate.

A pass covers the tested requests at that moment. Confirm access policy,
versioning, [backup recovery](BACKUPS.md), operational limits and durability
separately. Use the [native gateway exercise](GATEWAY-S3.md) and
[two-machine lab](TEST-LAB.md) for larger reads, restarts and real mounts.

## Test without a storage account

In the [Moto test environment](GATEWAY-S3.md), run the suite in an isolated
process with loopback and no external network access.

```sh
DRIFT_TEST_MOTO=1 python3 -I -B tests/test_astra_storage_check.py -v
```

The tests use synthetic credentials and a disposable loopback server. They
check each request's scope and preconditions, force both updates to reach the
server before Moto evaluates them sequentially, and simulate incompatible
responses. Omitting `DRIFT_TEST_MOTO` runs only the offline argument, endpoint
and diagnostic checks.

## Extended two-peer lab

The [extended Boat lab](TEST-LAB.md) runs this check on peer B through the
private tunnel to the disposable disk-backed VersityGW 1.12.0 on peer A.
The controller starts the check with an empty environment, loads the
generated lab credentials and requires the exact loopback endpoint. Each
trial gets a new child under `s3://astra-lab/preflight/<lab-run>/`. Its
objects remain separate from the peer and self-host workspaces.

The stage requires every probe to pass. A successful run saves
`storage-check.json` and includes the report under `storage_check` in
`summary.json`. Check `storage-check.log` if the stage fails. The pinned
VersityGW release passed the isolated single-host Linux tests and the two-peer
[Boat checks](RESULTS.md). Production storage needs its own validation.
The two-peer stage also exercises the private forwarding path.
