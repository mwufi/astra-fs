# Operate a private Astra FS gateway

Run one [gateway](GATEWAY.md) process for one workspace on a dedicated, trusted Linux amd64 host. Caddy terminates TLS on `127.0.0.1:8443` and forwards to HTTP on `127.0.0.1:8787`. Keep the default for a private tunnel or bind **only Caddy** to an allowlisted private interface. There is no public listener, automatic failover or distributed staging lock in this deployment.

**All valid clients can read the entire workspace**, including branch names, historical commits, paths and messages. A branch or subtree grant restricts writes. Use a separate host, store, state and role for different read audiences. Agents must have no shell access to this host, service accounts, instance credentials, object storage or backups. A local process could connect directly to the backend or impersonate it while the port is free.

## Prepare a fresh host

Use systemd 252+ with cgroup v2, Python 3.11+ at `/usr/bin/python3` with SQLite, and a maintained Caddy 2 build at `/usr/bin/caddy`. The proxy test uses Caddy 2.9.1 syntax and OpenSSL 3. Use glibc and a trusted, verified Linux x86-64 `drift` built for these sources. Check the release digest through your trusted distribution channel. Preflight checks the executable header and permissions only.

Use durable, encrypted storage with reliable file and directory sync, atomic rename, hard links and local advisory locks. Mount it before provisioning. Keep `state`, `store` and credentials separate. Avoid network filesystems for SQLite or local publication. Plan capacity before accepting uploads.

From the trusted source root, run the offline tests as an ordinary user. They use isolated temporary directories. The proxy test starts unprivileged loopback listeners with a disposable certificate and a private trust context. It runs the Python client against the gateway through Caddy, including a multi-block upload, a short range across a block boundary and credential revocation. Export `DRIFT_BIN` pointing at the absolute path of a trusted Linux binary to exercise Blood. Without that variable the test uses the Python reference codec.

```sh
python3 -B deploy/gateway/test_deploy.py
python3 -B deploy/gateway/test_proxy.py
```

The following commands are for a **new** host as root. They assume Debian-style account tools. Keep the code tree root-owned and immutable to both service users. The gateway imports the reference modules and mount adapter even with the native engine. The server requires no FUSE device.

```sh
set -eu
umask 022
test ! -e /opt/astra
useradd --system --user-group --no-create-home --home-dir /nonexistent --shell /usr/sbin/nologin astra
useradd --system --user-group --no-create-home --home-dir /nonexistent --shell /usr/sbin/nologin astra-proxy
install -d -o root -g astra -m 0750 /etc/astra /var/lib/astra
install -d -o astra -g astra -m 0700 /var/lib/astra/state /var/lib/astra/store
install -d -o root -g astra-proxy -m 0750 /etc/astra-proxy
install -D -m 0755 ./drift /opt/astra/drift
for file in scripts/astra_gateway.py scripts/astra_auth.py bridges/cloud/*.py \
            bridges/mount.py reference/driftfs/*.py store/s3_bridge.py deploy/gateway/preflight.py
do
    install -D -m 0644 "$file" "/opt/astra/$file"
done
install -m 0644 deploy/gateway/astra-*.service /etc/systemd/system/
install -o root -g astra-proxy -m 0640 deploy/gateway/Caddyfile /etc/astra-proxy/Caddyfile
```

The [gateway service](../deploy/gateway/astra-gateway.service) makes the host filesystem read-only except for its two data directories and private temporary space. The [proxy service](../deploy/gateway/astra-proxy.service) has a separate identity and runtime directory. Both drop capabilities and restrict sockets. Check the host's [filesystem protection](https://www.freedesktop.org/software/systemd/man/latest/systemd.exec.html) and [cgroup filters](https://www.freedesktop.org/software/systemd/man/latest/systemd.resource-control.html). IP filters can be ineffective without kernel BPF support. Enforce the network boundary independently in the host firewall and private network.

## Publish credentials

Keep one editable copy on a trusted admin machine and a read-only copy on the gateway. Set `admin_dir` to a private persistent directory and run the following once. Use a fresh private output directory per issuance. The bootstrap `agent` has workspace-wide write and fork authority. Revoke it **before** publishing this example. The example leaves a one-hour viewer and a one-hour writer for one job.

```sh
set -eu
umask 077
auth="$admin_dir/clients.json"
issued=$(mktemp -d)
python3 scripts/astra_auth.py init --auth-file "$auth" --output-dir "$issued" --expires-in 3600
python3 scripts/astra_auth.py revoke --auth-file "$auth" --name agent
python3 scripts/astra_auth.py add --auth-file "$auth" --name render-42 --branch job-42 \
    --subtree output --allow-fork --expires-in 3600 --output-dir "$issued"
```

Deliver `viewer.token` and `render-42.token` separately via your secret manager. Dispose of the temporary exports, including the revoked token. Keep raw tokens out of service configuration, command arguments, logs and URLs. Omit `--allow-fork` and provision the branch yourself to control the starting commit.

Transfer **only** the current `clients.json` to a protected root-only staging path on the gateway using your secure configuration channel. Set `incoming` to that path. As root, serialize updates, validate the candidate under the service identity and replace the installed copy atomically. Create the candidate in the destination directory so the rename stays on one filesystem.

```sh
set -eu
next=$(mktemp /etc/astra/.clients.XXXXXXXX)
install -o astra -g astra -m 0400 "$incoming" "$next"
runuser -u astra -- /usr/bin/python3 -I -B /opt/astra/scripts/astra_auth.py \
    list --auth-file "$next" >/dev/null
mv -fT "$next" /etc/astra/clients.json
sync -f /etc/astra
```

For immediate revocation, run `python3 scripts/astra_auth.py revoke --auth-file "$auth" --name render-42` on the admin machine and repeat the atomic deployment. Verify the old credential gets 401 and the independent viewer still works. The next request rereads the file. In-flight work can finish and downloaded copies remain. Rotation changes identity and strands unfinished uploads under the old grant. See [grant management](GATEWAY-AUTH.md). Keep clocks synchronized.

## Select the store and start

For local operation, keep the service as supplied. On a **confirmed empty** store only, create a first snapshot before opening traffic. For an existing store, verify the expected head against an independent record instead. The service omits `--init` so missing data cannot silently become a new workspace.

```sh
runuser -u astra -- sh -eu -c '
    umask 077
    seed=$(mktemp -d)
    /opt/astra/drift --store /var/lib/astra/store push "$seed" >/dev/null
    rmdir "$seed"
'
```

For S3, skip the local seed and follow the [S3 profile](#optional-s3-profile) first. Prepare the intended store with the same trusted CLI and service role. Never switch a live state directory between stores. Upload state is bound to the store location and endpoint.

Replace `astra.internal.example` in the [Caddyfile](../deploy/gateway/Caddyfile) with your private DNS name. Provision a matching [PEM certificate chain and key](https://caddyserver.com/docs/caddyfile/directives/tls) from your certificate manager as `/etc/astra-proxy/fullchain.pem` and `/etc/astra-proxy/privkey.pem`, owned by `root:astra-proxy` with mode 0640. Clients must trust the issuer. Automatic issuance, HTTP redirects, OCSP stapling and the admin API are disabled. Monitor expiry and restart the proxy after validating renewed files.

For remote use, change [bind](https://caddyserver.com/docs/caddyfile/directives/bind) to the specific private IPv4 address. Add a drop-in for `astra-proxy.service` with a `[Service]` section and `IPAddressAllow=` entries for trusted client CIDRs. Keep port 8787 loopback-only. Allow TCP 8443 only from those clients and enforce connection and rate limits at that boundary.

```sh
systemd-analyze verify /etc/systemd/system/astra-gateway.service /etc/systemd/system/astra-proxy.service
systemctl daemon-reload
systemctl enable --now astra-gateway.service astra-proxy.service
systemctl is-active astra-gateway.service astra-proxy.service
ss -ltn
curl --fail --silent --show-error http://127.0.0.1:8787/healthz
```

Each unit checks configuration before launching. Check the effective units and drop-ins with `systemctl cat` and review `systemd-analyze security` on the target host. Verify the listeners, start limits, cgroup enforcement and restart behavior there. Run the next checks from a trusted [CLI](CLOUD-CLI.md) client with the deployment name, CA bundle and a private viewer file. Use a viewer permitted to read **all** history.

```sh
export ASTRA_URL=https://astra.internal.example:8443
export SSL_CERT_FILE="$ca_bundle"
export ASTRA_TOKEN_FILE="$viewer_file"
curl --fail --silent --show-error --cacert "$ca_bundle" "$ASTRA_URL/healthz"
test "$(curl --silent --show-error --cacert "$ca_bundle" -o /dev/null \
    -w '%{http_code}' "$ASTRA_URL/v1/head")" = 401
python3 scripts/astra.py head main >/dev/null
```

`GET /healthz` checks process reachability. Add a periodic authenticated read of a small known file pinned to an independently recorded commit and compare its digest. A healthy listener can coexist with an unreachable store, missing head or failed auth deployment.

## Optional S3 profile

1. Dedicate a general-purpose bucket to this read audience. Enable [Block Public Access](https://docs.aws.amazon.com/AmazonS3/latest/userguide/access-control-block-public-access.html) and [Versioning](https://docs.aws.amazon.com/AmazonS3/latest/userguide/Versioning.html) before loading data. Protect historical versions and keep a separate backup. Disable lifecycle expiry of live objects. Use trusted HTTPS endpoints and appropriate encryption. With [SSE-KMS](https://docs.aws.amazon.com/AmazonS3/latest/userguide/UsingKMSEncryption.html), scope `kms:GenerateDataKey` and `kms:Decrypt` to the intended key and review its key policy.
2. Use a dedicated [workload role](https://boto3.amazonaws.com/v1/documentation/api/latest/guide/credentials.html) for the gateway and its worker. Prevent other local processes from using the credential endpoint. Adapt [s3-role.json](../deploy/gateway/s3-role.json) to the bucket and exact prefix. It grants bucket listing because [missing GETs can return 403 without ListBucket](https://docs.aws.amazon.com/AmazonS3/latest/API/API_GetObject.html). This reveals **all key names in the bucket**. Object reads and conditional writes are limited to four namespaces. The role has no delete, version management, backup or bucket administration permissions. Review all effective grants and enforce [conditional writes in the bucket policy](https://docs.aws.amazon.com/AmazonS3/latest/userguide/conditional-writes-enforce.html) too.
3. Create a root-owned `/opt/astra/venv` with `/usr/bin/python3 -m venv /opt/astra/venv` under umask 022. Install a locked, reviewed `boto3>=1.36,<2` and dependencies there. Both the Python server and the native worker need this environment. The worker loads `store/s3_bridge.py` and `reference/driftfs/store.py`. Preflight checks the installed SDK model offline.
4. Copy [s3.conf](../deploy/gateway/s3.conf) to `/etc/systemd/system/astra-gateway.service.d/s3.conf`. Replace the reserved example bucket, prefix, region, resolver and endpoint ranges. Use a simple lowercase, hyphenated bucket name and a nonempty prefix without dot segments. Permit only the needed private S3, DNS and credential addresses. Remove the EC2 metadata address if unused. This drop-in retains the default-deny filter and removes write access to the local store. Keep local state on durable disk. Reload systemd after edits.
5. Run the [storage compatibility check](STORAGE-CHECK.md) on a disposable prefix with equivalent policy. Verify a missing key, exact byte range, consistent reads and two competing conditional writes with exactly one winner. Confirm denied deletes and unconditioned writes through policy review. [S3 conditional PUT](https://docs.aws.amazon.com/AmazonS3/latest/userguide/conditional-writes.html) uses `If-None-Match: *` for creation and a single observed ETag in `If-Match` for a ref update. Treat validators as opaque. A lost response can hide success. Confirm the resulting head before any retry. The sample SDK read timeout is 15 seconds per attempt. An operation may perform many requests.

## Limits and monitoring

| Resource | Starting budget and action |
| --- | --- |
| HTTP | Caddy forwards up to eight concurrent upstream connections. Enforce separate ingress limits. Send fixed-length bodies up to 8 MiB, JSON up to 64 KiB and file reads in ranges up to 8 MiB. Allow 30 seconds per request body. Publish calls may take minutes. |
| Gateway | Two CPU equivalents, 96 tasks, 1,024 descriptors per process, 1.5 GiB soft memory threshold and 2 GiB hard limit. The proxy has its own 256 MiB limit. Load-test realistic trees, S3 workers and concurrent publications. Alert on throttling, OOM, saturated readers and restarts. |
| Staging | Defaults are 32 GiB per upload and 64 GiB reserved across uploads. Set `--max-upload-bytes` and `--max-staged-bytes` on the service command to lower these. Reservations do not allocate disk blocks. Reserve additional space for SQLite, temporary files and safety margin. Stages and receipts expire after 24 hours of inactivity. Keep the original upload source. |
| Store | Plan separately for all history, failed publications, snapshots and backups. No garbage collector bounds growth. Monitor free bytes and inodes, upload reservations, S3 request cost and backup age. Stop admitting writes before exhaustion. |

The [proxy](https://caddyserver.com/docs/caddyfile/directives/reverse_proxy) streams request and response bytes, preserves range and conditional headers, disables compression and sets `private, no-store, no-transform`. The [body cap](https://caddyserver.com/docs/caddyfile/directives/request_body) also applies while streaming. A disconnected client can leave a publication running. Keep request logging, tracing and caches disabled on every hop. Restrict journal access and retention. Refs, URLs, query strings, paths, object keys, credentials, digests and receipt IDs are sensitive. Monitor aggregate status counts, timings and synthetic probes without recording those values.

## Back up and restore

Use [the offline backup command](BACKUPS.md) to export branch histories, retain a separately trusted manifest digest and audit a fresh local recovery copy. Preserve pending gateway state and detached pins separately.

1. Set a recovery point and time target. Stop new traffic, let clients finish and quiesce **all** writers, including maintenance tools. Stop the proxy and then the gateway. Confirm both are inactive. Preserve the entire state directory including SQLite and journal files, receipts and `transfers/`. A live copy of the database alone cannot recover partially written uploads.
2. Capture a consistent, encrypted snapshot of local `store/` and `state/` together. For S3 capture the current version IDs for all keys at that same quiescent point, including all refs, and copy the actual versions to independent storage under a separate backup role. Preserve independently trusted branch heads, release checksums and configuration. Keep the latest auth and revocation record separately. Verify backup integrity before rotating old copies.
3. Restore into an isolated, empty target with traffic blocked. Preserve owner IDs and permissions or remap to the dedicated accounts. Restore all immutable objects before refs. For S3, use a separate recovery role. If the store location changes, retain the old state offline, start with empty private state and have clients reconcile incomplete uploads from the original source.
4. Run `/opt/astra/drift --store "$restored_store" audit` under the service identity with the appropriate environment. Compare every restored branch head to the independent record and run `verify main --history` plus a representative pinned range read. Hash checks cannot detect a valid rollback. Investigate discrepancies before cutover. Restore current grants only, test revocation and exercise a fresh scoped write on a disposable recovery copy. Record elapsed recovery time and repeat the drill after upgrades.

## Outage procedure

- **TLS or 502/504 errors** — Check certificate validity, listener addresses, both unit states and local health first. Then check the authenticated canary, DNS, role, endpoint allowlist, bucket region and storage health. Keep authentication enforced while diagnosing. Inspect private journals for startup or storage errors.
- **401/403** — Check clock, expiry, the live 0400 owner and grant scope. For compromise, restrict ingress immediately, revoke that identity, republish the current file and check affected refs against trusted history. Preserve evidence outside the workspace.
- **Timeout, restart or 409/412** — Pin the original base and keep the source, message, upload identity and receipt. Inspect the head and history. Resume only the identical upload with the same credential and explicit original `--base` while its record survives. If a client reports a changing source, wait for the file to close and its metadata to settle, then verify its bytes before resuming. Reconcile an advanced head before republishing. Automatic receipt recovery examines at most 64 first-parent commits. Never replay a branch move blindly.
- **503, 507, OOM or disk pressure** — Reduce concurrency, pause writers and preserve the state and store. Check quotas, cgroup events, bytes and inodes. Expand capacity or restore a verified copy. Never clear transfer files or delete packs to free space. After fixing the cause, reset any systemd start-limit failure and verify both probes.
- **Corruption or upgrade rollback** — Fence writers, snapshot the failed instance and use the restore procedure. Roll back the executable and matching modules together only after checking state and storage compatibility. Restart a single gateway, verify trusted heads and grants, then reopen ingress.
