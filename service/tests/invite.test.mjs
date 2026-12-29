import assert from "node:assert/strict";
import { test } from "node:test";
import { mkdtempSync, mkdirSync, readFileSync, rmSync, statSync, symlinkSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { createHash } from "node:crypto";
import { provision } from "../invite.mjs";

const origin = "https://astra-signin.lab.workers.dev";
const hash = s => createHash("sha256").update(s).digest("hex");

test("the invite is private, bound to the origin and never overwritten", t => {
  const base = mkdtempSync(join(tmpdir(), "astra-invite-"));
  t.after(() => rmSync(base, { recursive: true, force: true }));
  for (const invalid of [origin + "/", origin + "/path", origin + "?query", origin.replace("https:", "http:"), "https://user@test.workers.dev"]) {
    assert.throws(() => provision(invalid, base));
  }
  const data = provision(origin, base);
  const location = join(base, "Astra FS", "SignIn", hash(origin) + ".invite");
  const code = readFileSync(location, "ascii").trim();
  assert.ok(/^[a-f0-9]{64}$/.test(code));
  assert.ok(data.hash !== code && data.hash === hash(code));
  assert.ok(data.until > Date.now() / 1000 + 6 * 86400);
  assert.equal(statSync(location).mode & 0o777, 0o600);
  assert.throws(() => provision(origin, base), { code: "EEXIST" });
  assert.ok(code === readFileSync(location, "ascii").trim());
});

test("a symlink cannot receive an invitation", t => {
  const base = mkdtempSync(join(tmpdir(), "astra-invite-"));
  t.after(() => rmSync(base, { recursive: true, force: true }));
  mkdirSync(join(base, "other"));
  symlinkSync(join(base, "other"), join(base, "Astra FS"));
  assert.throws(() => provision(origin, base));
});
