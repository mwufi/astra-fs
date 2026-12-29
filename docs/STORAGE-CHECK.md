# Check Amazon S3 or Cloudflare R2 compatibility before deploying Astra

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
2. For Amazon S3, use a general-purpose bucket in its actual region. Adapt the
   [example role](../deploy/gateway/s3-role.json) to the test bucket.
   Replace its object prefix `tenant/` with e.g. `astra-ci/astra-check-*/`.
   Allow reads and conditional creates under `commits/`, `pages/`, `packs/`
   and `refs/`. Only refs need conditional updates. Permit listing the generated
   child and ensure a missing object yields HTTP 404. The sample role permits
   listing all names in its bucket, so isolate that bucket. Review denial of
   deletes and unconditional writes separately. The probe never tries them.
   For Cloudflare R2 use the separate access and endpoint checks below.
3. Substitute the lowercase test bucket name and parent below. Use a nonempty
   parent made of letters, digits, dashes, underscores and single slashes
   between components. Both flags are required before SDK setup.

```sh
python3 -I -B scripts/astra_storage_check.py \
  --s3-scratch s3://YOUR-PRIVATE-TEST-BUCKET/astra-ci --write-scratch
```

## Cloudflare R2 setup and limits

Use a private, disposable R2 bucket and a short-lived test credential scoped
to that bucket. Verify the effective permissions separately. The example AWS
IAM policy applies to AWS. A bucket-scoped R2 token can permit more operations
than this probe uses. Supply credentials through a secret manager or a
protected SDK profile and keep the bucket separate from production.

Use the [R2 S3 API endpoint](https://developers.cloudflare.com/r2/examples/aws/boto3/)
for the bucket's jurisdiction. Set `AWS_ENDPOINT_URL_S3` to
`https://<ACCOUNT_ID>.r2.cloudflarestorage.com` or the corresponding
jurisdiction endpoint. Keep the bucket name in the `s3://` URI. Use
`AWS_DEFAULT_REGION=auto`. Both the adapter and probe select SigV4, region
`auto`, path-style addressing and fixed-length PUTs for these hosts.
They skip optional streaming checksum trailers on R2. AWS retains the SDK's
regional and checksum defaults. Use a dedicated process environment so the
endpoint and credentials always refer to the same service.

[R2 limits concurrent writes to the same key](https://developers.cloudflare.com/r2/platform/limits/)
to one per second. Every publication to a branch targets the same ref key.
Budget for that rate per branch, including retries. Batch related changes or
use separate branches under sustained contention. A passing probe measures
conditional behavior at this load and says nothing about sustained throughput.

## Interpret the result

Exit 0 requires a JSON report with `ok: true` and `step: "complete"`. The probe
checks the following in one child. Its request guard restricts listings to the
exact child with a trailing slash and object operations to the generated keys.

| Step | Required behavior |
| --- | --- |
| `empty_prefix`, `missing_key` | A complete empty listing and an absent `refs/main` returning 404 before the first write. A 403 stops the run. |
| `immutable_puts`, `create_ref`, `duplicate_create` | Create all objects with `If-None-Match: *` and HTTP 200. Recreating the ref with different bytes returns 412 and leaves its bytes and ETag unchanged. |
| `byte_range` | HTTP 206 for eight exact bytes crossing the 128 KiB frame boundary, with the expected length and `Content-Range`. |
| `competing_updates`, `stale_update` | Two workers submit different children using the same observed ETag in `If-Match`. One receives 200 and one receives 409 or 412. A later update with the original ETag must return 412. The winning bytes and new validator remain readable. |
| `readback`, `inventory` | Verify the base, winner and losing proposal from storage, including full synthetic packs. The final listing matches every expected key and size. |

The [AWS conditional write rules](https://docs.aws.amazon.com/AmazonS3/latest/userguide/conditional-writes.html)
and [R2 S3 compatibility table](https://developers.cloudflare.com/r2/api/s3/api/)
describe the required preconditions. The probe records observed PUT responses
in `put_http`, including separate lists for the two competitors. For example,
`"stale": [429, 412]` shows a throttled attempt followed by a rejected stale
validator. A 429 alone can never establish a conflict.

Exit 1 reports the failed `step`, `error`, observed `error_http` when available
and a `run` identifier. Exit 2 indicates invalid arguments. The probe omits
bucket, endpoint, ETags, object data and raw SDK diagnostics.

## Retry and reconciliation

The probe and adapter disable automatic SDK retries for all PUTs, including
immutable uploads on AWS. The adapter keeps normal SDK retries for reads.
An injected boto3 writer must use `Config(retries={"total_max_attempts": 1})`.
On an explicit HTTP 429 the adapter repeats the same bytes and condition
at most twice. It waits one then two seconds plus a small random delay.
A longer integer `Retry-After` sets the minimum wait up to five seconds.
A larger or unsupported value ends the attempt. For immutable objects, the
adapter retries 409 races within that same budget and verifies the existing
bytes on 412. A ref 409 or 412 goes straight to the caller as a conflict.

A timeout, disconnect or 5xx can follow a successful publication. The adapter
propagates the error without replay. For a failed ref check, the probe tries
one read of the current ref and reports `ref_readback` as `base`,
`candidate_1`, `candidate_2`, `missing` or `other`. This observation cannot
turn a failed run into a pass. Secondary `readback_error` or
`inventory_error` fields preserve the first failure. Inspect that scratch
child before starting a new run. Each attempt costs requests and storage.

For an actual publication, retain the original base and candidate ID. Check
the head and history for that candidate before deciding whether to resubmit.
The branch may already have advanced again. Keep unresolved changes available
for review and never substitute a newer ETag on a retry.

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
responses, 429s, timeouts and lost acknowledgements. The AWS and R2 signing
tests intercept SDK requests before transport. Omitting `DRIFT_TEST_MOTO`
runs the dependency-free retry, precondition, argument, endpoint and
diagnostic checks. These results do not certify a live provider or policy.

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
