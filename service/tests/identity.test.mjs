import { test } from "node:test";
import { DatabaseSync } from "node:sqlite";
import { createHash, randomBytes } from "node:crypto";
import assert from "node:assert/strict";
import { Identity } from "../identity.mjs";
import worker from "../worker.mjs";

const nonce = () => randomBytes(32).toString("hex");
const hash = value => createHash("sha256").update(value).digest("hex");
const origin = "https://signin.example.workers.dev";

function fixture(t) {
  const db = new DatabaseSync(":memory:");
  t.after(() => db.close());
  const storage = {
    sql: {
      exec(query, ...args) {
        if (query.includes("CREATE TABLE")) return db.exec(query);
        const result = db.prepare(query).all(...args);
        return { toArray: () => result };
      },
    },
    transactionSync(cb) {
      db.exec("BEGIN");
      try {
        const result = cb();
        db.exec("COMMIT");
        return result;
      } catch (e) { db.exec("ROLLBACK"); throw e; }
    },
  };
  let now = 100;
  const invite = nonce();
  const env = { ASTRA_INVITE_HASH: hash(invite), ASTRA_INVITE_UNTIL: "800", ASTRA_ORIGIN: origin };
  const open = () => new Identity(storage, env, () => now);
  return { invite, env, db, open, service: open(), advance: delta => { now += delta; } };
}

test("registration is restricted to a live invitation and never returns the invitation", async t => {
  const { service, invite, advance, env } = fixture(t);
  const id = nonce();
  await assert.rejects(service.start({ id, invite: nonce() }), { status: 403 });
  await assert.rejects(service.start({ id, invite, account: "spoofed" }), { status: 400 });
  await assert.rejects(service.start({ id, invite, storageKey: "forbidden" }), { status: 400 });
  const started = await service.start({ id, invite });
  assert.equal(started.state, "register");
  await assert.rejects(service.start({ id }), { status: 409 });
  const info = await service.options({ id });
  assert.ok(!JSON.stringify(info).includes(invite));
  assert.equal(info.options.authenticatorSelection.residentKey, "required");
  assert.equal(info.options.authenticatorSelection.userVerification, "required");
  assert.equal(info.options.rp.id, new URL(origin).hostname);
  assert.ok(info.code === started.code);
  assert.equal(info.expires, 400);
  assert.equal(service.nextExpiry(), 400);
  env.ASTRA_INVITE_HASH = hash(nonce());
  await assert.rejects(service.options({ id }), { status: 403 });
  env.ASTRA_INVITE_HASH = hash(invite);
  advance(300);
  await assert.rejects(service.options({ id }), { status: 410 });
  service.prune();
  assert.equal(service.nextExpiry(), null);
  advance(400);
  await assert.rejects(service.start({ id, invite }), { status: 403 });
});

test("browser challenge is fresh, single-use and discoverable", async t => {
  const { service } = fixture(t);
  const verifier = nonce();
  const id = hash(verifier);
  assert.equal((await service.start({ id })).state, "login");
  const first = await service.options({ id });
  const second = await service.options({ id });
  assert.notEqual(first.options.challenge, second.options.challenge);
  assert.equal(second.options.userVerification, "required");
  assert.deepEqual(second.options.allowCredentials || [], []);
  await assert.rejects(service.complete({ id, response: {} }), { status: 403 });
  await assert.rejects(service.complete({ id, response: {} }), { status: 409 });
  assert.deepEqual(await service.poll({ verifier }), { pending: true });
  await service.dispatch("browser/cancel", { id });
  await assert.rejects(service.poll({ verifier }), { status: 410 });
  await service.start({ id });
  await assert.rejects(service.dispatch("device/cancel", { verifier: id }), { status: 410 });
  await service.dispatch("device/cancel", { verifier });
  await assert.rejects(service.options({ id }), { status: 410 });
});

test("same code on a second verifier cannot claim a session, exactly one poll succeeds", async t => {
  const { db, service, open, advance } = fixture(t);
  const verifier = nonce();
  const id = hash(verifier);
  await service.start({ id });
  // Stand in for the browser only here. The end-to-end test exercises actual WebAuthn.
  db.prepare("UPDATE requests SET authorized=? WHERE id=?").run(nonce().slice(0, 32), id);
  await assert.rejects(service.poll({ verifier: id }), { status: 410 });
  await assert.rejects(service.dispatch("browser/cancel", { id }), { status: 409 });
  const results = await Promise.allSettled([service.poll({ verifier }), open().poll({ verifier })]);
  assert.equal(results.filter(r => r.status === "fulfilled").length, 1);
  const { token, account, expires } = results.find(r => r.status === "fulfilled").value;
  const auth = "Bearer " + token;
  const resumed = open();
  const stored = db.prepare("SELECT digest FROM sessions").get().digest;
  assert.ok(stored !== token && stored === hash(token));
  assert.deepEqual({ ...await resumed.dispatch("session", {}, auth) }, { account, expires });
  await assert.rejects(service.dispatch("session", {}, "Bearer " + stored), { status: 401 });
  advance(14 * 86400);
  await assert.rejects(service.dispatch("session", {}, auth), { status: 401 });
  resumed.prune();
  assert.equal(resumed.nextExpiry(), null);
});

test("input limits, alternate hosts, browser origin and throttling fail before account access", async () => {
  let count = 0;
  const pass = { limit: () => ({ success: true }) };
  const env = { ASTRA_ORIGIN: origin, STARTS: pass, REQUESTS: pass,
    ACCOUNTS: { getByName() { count++; throw new Error("unexpected DO request"); } } };
  const request = (route, settings) => worker.fetch(new Request(origin + route, {
    method: "POST", body: "{}", headers: { "Content-Type": "application/json" }, ...settings,
  }), env);
  for (const [route, settings, status] of [
    ["/v1/browser/options", {}, 403], ["/v1/device?invite=no", {}, 404],
    ["/v1/device", { headers: { origin: "null" } }, 403],
    ["/v1/device", { body: "x".repeat(32769) }, 413],
    ["/v1/device", { headers: {} }, 415], ["/v1/unknown", {}, 404],
  ]) {
    const response = await request(route, settings);
    assert.equal(response.status, status);
    assert.match(response.headers.get("cache-control"), /no-store/);
  }
  env.STARTS = { limit: () => ({ success: false }) };
  assert.equal((await request("/v1/device")).status, 429);
  env.ASTRA_ORIGIN += ".invalid";
  assert.equal((await request("/v1/device")).status, 404);
  assert.equal(count, 0);
});
