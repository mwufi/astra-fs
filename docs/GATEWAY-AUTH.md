# Private access to one Astra workspace

**Every valid token can read every branch, commit and file in this store.** A write grant limits publications. Use separate gateways, object prefixes and service credentials for separate read audiences. An agent with direct access to the underlying object store can bypass gateway policy.

## Give an agent a publishing target

Run these commands in the source checkout on a trusted administrator's machine with Python 3.10+ on Linux or macOS. Keep the private directory outside any served workspace, uploads, repository or shared cache.

```sh
umask 077
private="$(mktemp -d)"
auth="$private/clients.json"
python3 scripts/astra_auth.py init --auth-file "$auth" --output-dir "$private/setup"
python3 scripts/astra_auth.py add --auth-file "$auth" --output-dir "$private/render" \
    --name render-01 --branch daily-render --subtree videos --allow-fork --expires-in 3600
python3 scripts/astra_auth.py revoke --auth-file "$auth" --name agent
python3 scripts/astra_auth.py list --auth-file "$auth"
```

If you started [the gateway lab](GATEWAY.md), use the **same** admin file at `"$work/clients.json"`. That example already creates the scoped renderer and revokes the initial broad writer. Initializing an unrelated file cannot grant access to the running service.

Keep the admin file in a durable, protected location after trying this example. The temporary directory above suits a lab. The tool creates three separate credentials.

| File | Who gets it | Permissions |
| --- | --- | --- |
| `setup/viewer.token` | Mac viewer | All reads |
| `setup/agent.token` | Trusted lab coordinator only | All reads, writes and forks until revoked in the example |
| `render/render-01.token` | One cloud rendering job | All reads, creation of the branch `daily-render` and publication to `videos` or `videos/…` on that branch for one hour |

Use a secret manager to deliver each live token only to its intended client. The agent CLI takes `ASTRA_TOKEN_FILE` pointing at a private file. The gateway accepts `--auth-file` pointing at the **JSON file only**. Keep the token files off the service host when possible. A token grants its full permissions to anyone holding it. Use HTTPS with certificate validation for remote access or a private SSH tunnel bound to loopback. Send the token in one [Authorization header](https://www.rfc-editor.org/rfc/rfc6750.html#section-2.1). Keep it out of URLs, process arguments, logs and shell history.

## Set the narrowest useful grant

- `add` and its alias `grant` require an unused name. The default is read-only. Names start with an ASCII letter or digit and allow additional letters, digits, underscores and hyphens up to 64 characters in total.
- `--branch NAME` grants writes to one exact, case-sensitive branch. Only `--all-branches` grants a writer access to every branch. Either option can take a relative UTF-8 `--subtree`. Path comparisons respect component boundaries, so `videos` excludes `videos-old`. Pre-create any required parent directories above the grant root.
- `--allow-fork` authorizes creation of the target branch from **any readable commit**. The new branch can contain a complete existing tree. The subtree applies to subsequent writes. Pre-create the branch and omit this option when an agent should only publish into an existing tree.
- `--expires-in SECONDS` sets a positive lifetime relative to the issuing machine's clock. Both initial tokens take the same lifetime when set on `init`. Keep issuer and gateway clocks synchronized. Omitted lifetimes have no expiry. The `list` command displays Unix expiration seconds, or `null` for a grant without expiry.
- Guard every write operation against the grant. In particular, a missing parent inserted by the gateway needs its own check. A granted path never authorizes traversal of stored symlinks.

## Rotate or revoke

```sh
python3 scripts/astra_auth.py rotate --auth-file "$auth" --name render-01 \
    --output-dir "$private/rotation" --expires-in 3600
# Deliver rotation/render-01.token to the replacement job through the secret manager.
```

When the job ends, invalidate the current credential separately.

```sh
python3 scripts/astra_auth.py revoke --auth-file "$auth" --name render-01
```

Each rotation issues a new identity, preserves the write policy and retains the old absolute expiry unless given a new lifetime. An expired grant needs a fresh lifetime. The CLI refuses to overwrite a token file. Use a fresh output directory for each rotation. A new identity cannot resume the old token's staged uploads. For overlapping access, add a new client name first, switch jobs, then revoke the old name. Change permissions by issuing a fresh grant.

The gateway rereads its configured file on each request. A revocation takes effect when that file changes, including on existing HTTP connections. An in-flight request may finish. Copies of previously read data remain available to their holders. For a separately deployed service copy, install the updated file atomically on **each** gateway and verify the old credential is denied. Restoring an older file can reactivate revoked grants. Preserve the current list separately from workspace backups.

## File handling and limits

The CLI uses [Python's secrets module](https://docs.python.org/3/library/secrets.html) for 32 random bytes per token. A credential record includes a SHA-256 identifier and a token-keyed HMAC of its policy. Editing the scope or expiration by hand invalidates that credential. Anyone who can replace the JSON file can issue credentials. Protect the file and its parent directories accordingly.

The administration directory must belong to the issuing user and deny group and other writes. Token directories must be private to that user. Token and admin files are created with mode 0600. A gateway reads a regular, single-link 0600 or read-only 0400 file owned by its service account. Symlinks are rejected. For a protected deployment, keep the editable admin copy separate and publish the 0400 service copy under a root-controlled directory.

The local CLI serializes changes with a directory lock, flushes new tokens and the updated JSON, then publishes the file using a create-only link on initialization or an [atomic replacement](https://docs.python.org/3/library/os.html#os.replace) on updates. Operate from one admin copy on a local POSIX filesystem. Token delivery and publication are separate steps. If a process stops unexpectedly, check `list` and reissue uncertain credentials. Never assume a leftover token file is active.

The JSON limit is 1 MiB. Malformed or duplicate keys, duplicate client names or IDs, unsafe file permissions and unavailable files fail closed. This small-workspace design needs an external identity service for federated login, tenant separation or large client populations.

Run `python3 tests/test_astra_auth.py` to exercise scoped writes, expiration, rotation, malformed inputs, failed updates and concurrent issuers offline.
