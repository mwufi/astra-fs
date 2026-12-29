# Invite-only Astra sign-in

This optional Cloudflare Worker handles identity. It serves a public HTTPS page, accepts an invitation for registration and requires an enrolled passkey for sign-in. The Mac opens the browser and displays a six-digit code to compare. Each pending request expires after five minutes. The Mac keeps its account session in the login Keychain. A session expires after 14 days or on revocation.

The Worker has no bucket binding. It receives neither S3 keys nor a workspace listing. Signing out of Astra leaves the local drive configuration alone. A new Mac still needs permission to open the [private R2 workspace](../docs/PRIVATE-R2.md). Losing a passkey cannot grant someone access to the R2 key via this service. Keep independent recovery methods for the Mac, the passkey and the bucket.

## Try the private service on a Mac

In a build configured for your operator, choose **Sign in with a passkey** at launch. If a workspace is already open, choose **Workspace details → Sign in to Astra…**. Approve only a request you started, on the expected HTTPS origin, when the browser and app show matching codes. The first sign-in on an invited Mac registers a discoverable passkey. Afterward you can use that passkey to sign in. The web page alone cannot enroll a new user.

## Test locally

Use Node 24.12 or another supported release with [`import.meta.main`](https://nodejs.org/api/esm.html#importmetamain). Run these in `service/`.

```sh
npm ci --ignore-scripts --no-audit --no-fund
npm test
npm run test:browser
```

The browser check needs Chrome. It runs Wrangler on loopback with temporary state and a virtual authenticator. It checks invitation replay, code matching, sign-in, cancellation and sign-out. It never loads the operator’s invitation.

## Deploy an isolated service

Use an account where you can deploy a Worker and a SQLite-backed Durable Object. These can incur usage charges. Confirm the Workers subdomain in that account and use an unused Worker name. The configuration in [wrangler.jsonc](wrangler.jsonc) uses `astra-signin`. Change the name and the public origin together for a different service.

1. Sign in with [Wrangler](https://developers.cloudflare.com/workers/wrangler/commands/) and confirm the target with `npx wrangler whoami`. Use separate authenticated profiles for unrelated accounts.
2. On the Mac receiving the invitation, generate a one-use invitation with the exact public origin. Keep the same shell open through deployment. Do not use a trailing slash. The example value below is a placeholder.
3. Deploy with the public origin, stable realm name, invitation digest and expiry. The Worker checks the digest and records its one-time use.

```sh
set -eu
export ASTRA_ORIGIN=https://astra-signin.example.workers.dev
invitation=$(node invite.mjs)
hash=$(printf '%s' "$invitation" | node -p 'JSON.parse(require("node:fs").readFileSync(0,"utf8")).hash')
until_time=$(printf '%s' "$invitation" | node -p 'JSON.parse(require("node:fs").readFileSync(0,"utf8")).until')
npx wrangler deploy \
  --var "ASTRA_ORIGIN:$ASTRA_ORIGIN" \
  --var "ASTRA_REALM:private" \
  --var "ASTRA_INVITE_HASH:$hash" \
  --var "ASTRA_INVITE_UNTIL:$until_time"
```

Only the digest and expiration are printed by the provisioning command. The raw invitation stays in an owner-only file under `~/Library/Application Support/Astra FS/SignIn`. The command refuses to overwrite an existing invitation. Registration consumes the invitation. It expires after seven days even if unused. Keep the raw invitation out of Git, logs, environment variables and build products. A deployment has one currently accepted invitation digest. Issuing another one replaces eligibility for the previous invitation. Use the same origin and realm on updates so existing passkeys resolve to their enrolled accounts.

For a login-only redeploy after enrollment, supply `ASTRA_ORIGIN` and `ASTRA_REALM`, omit the two invite variables and confirm that no invite variables remain. Avoid a bare `wrangler deploy` that drops the origin. There is no built-in public signup or password-based account recovery.

## Verify the live handoff and build the app

From the repository root, on macOS, using the operator’s actual public origin from the previous step, run the following.

```sh
export ASTRA_SERVICE_ORIGIN="$ASTRA_ORIGIN"
bash mac/Tests/check-account-live.sh
bash mac/build.sh --with-blood --with-finder --with-r2 --output "$HOME/Library/Caches/dev.astrafs.desktop/Build"
```

The explicit live check starts one uninvited login through the native Swift API, verifies the page and browser options, cancels and expects a second cancellation to return HTTP 410. It does not register a passkey, read the invitation or access Keychain. [Mac packaging](../docs/MAC-BUILD.md) covers local signing and release prerequisites.

## Service boundaries

[SimpleWebAuthn](https://simplewebauthn.dev/docs/packages/server) verifies passkey responses against the configured relying party and origin. One [SQLite Durable Object](https://developers.cloudflare.com/durable-objects/api/sqlite-storage-api/) per origin and realm stores accounts, credential public keys, invitation-use records, pending challenges and session digests. The deployment disables preview URLs and application observability. Provider infrastructure can still process connection metadata. Rate limits apply to the device and browser endpoints. A public website is reachable even when registration is closed. This pilot does not provide team discovery, remote grant distribution, billing or a hosted file gateway.
