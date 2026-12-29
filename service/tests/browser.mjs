import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { createHash, randomBytes } from "node:crypto";
import { mkdtemp, rm } from "node:fs/promises";
import { once } from "node:events";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { setTimeout as delay } from "node:timers/promises";
import { createServer } from "node:net";
import { chromium } from "playwright-core";

const random = () => randomBytes(32).toString("hex");
const hash = s => createHash("sha256").update(s).digest("hex");

export async function exercise(origin, invite) {
  const api = async (route, body, status, token, requestOrigin = null) => {
    const headers = { "Content-Type": "application/json" };
    if (requestOrigin !== null) headers.Origin = requestOrigin;
    if (token) headers.Authorization = "Bearer " + token;
    const resp = await fetch(origin + "/v1/" + route, {
      method: "POST", headers, body: JSON.stringify(body), redirect: "error",
    });
    assert.equal(resp.status, status, route + " returned HTTP " + resp.status);
    assert.match(resp.headers.get("Cache-Control") || "", /no-store/);
    return resp.json();
  };
  const create = async (invitation) => {
    const verifier = random();
    const id = hash(verifier);
    const request = await api("device", { id, invite: invitation }, 200);
    assert.match(request.code, /^\d{6}$/);
    assert.equal(request.interval, 3);
    assert.equal(request.state, invitation ? "register" : "login");
    return { verifier, id, code: request.code };
  };
  const root = await fetch(origin, { redirect: "error" });
  assert.equal(root.status, 200);
  assert.match(root.headers.get("content-security-policy"), /frame-ancestors 'none'/);
  assert.equal(root.headers.get("referrer-policy"), "no-referrer");
  assert.ok(!root.headers.has("set-cookie"));
  await root.arrayBuffer();
  await api("device", { id: random(), invite: random() }, 403);
  await api("device", { id: random() }, 403, null, "https://other.example");
  await api("session", {}, 401, random());
  await api("browser/options", { id: random() }, 403);
  const browser = await chromium.launch({ channel: process.env.CHROME_CHANNEL || "chrome", headless: true });
  try {
    const page = await browser.newPage();
    const session = await page.context().newCDPSession(page);
    await session.send("WebAuthn.enable");
    await session.send("WebAuthn.addVirtualAuthenticator", { options: {
      protocol: "ctap2", transport: "internal", hasResidentKey: true,
      hasUserVerification: true, isUserVerified: true, automaticPresenceSimulation: true,
    } });
    const issues = [];
    const titles = [];
    page.on("pageerror", e => issues.push(e.name));
    page.on("request", req => {
      if (!req.url().startsWith(origin + "/") || req.url().includes("#") || req.url().includes("?") || req.headers().cookie) issues.push("request");
    });
    page.on("response", resp => {
      if (resp.status() >= 400) issues.push(new URL(resp.url()).pathname + " " + resp.status());
    });
    const title = async (label) => {
      try {
        await page.getByRole("heading", { name: label, exact: true }).waitFor({ timeout: 12000 });
      } catch {
        throw new Error("Expected " + label + ", got " + await page.locator("#title").textContent() +
          ", browser errors " + issues.join(","));
      }
      titles.push(label);
    };
    const open = async (req, label) => {
      await page.goto(origin + "/sign-in#" + req.id);
      await title(label);
      assert.ok(page.url() === origin + "/sign-in");
      assert.ok((await page.locator("#code").innerText()).replace(/\s/g, "") === req.code);
    };
    const confirm = async (req, label) => {
      assert.equal((await api("poll", { verifier: req.verifier }, 202)).pending, true);
      await page.locator("#primary").click();
      await title(label);
      const result = await api("poll", { verifier: req.verifier }, 200);
      assert.ok(/^[a-f0-9]{64}$/.test(result.token) && /^[a-f0-9]{32}$/.test(result.account));
      await api("poll", { verifier: req.verifier }, 410);
      assert.equal((await api("session", {}, 200, result.token)).account, result.account);
      await api("logout", {}, 200, result.token);
      await api("session", {}, 401, result.token);
      return result.account;
    };
    const registration = await create(invite);
    const duplicate = await create(invite);
    await open(registration, "Create a passkey");
    const account = await confirm(registration, "Passkey created");
    await api("device", { id: random(), invite }, 403);
    await api("browser/options", { id: duplicate.id }, 403, null, origin);
    await api("browser/complete", { id: registration.id, response: {} }, 410, null, origin);
    const login = await create();
    await open(login, "Confirm your Mac");
    assert.equal(await confirm(login, "Sign-in approved"), account);
    const closed = await create();
    await api("device/cancel", { verifier: closed.verifier }, 200);
    await api("browser/options", { id: closed.id }, 410, null, origin);
    const cancelled = await create();
    await open(cancelled, "Confirm your Mac");
    await page.locator("#cancel").click();
    await title("Sign-in cancelled");
    await api("poll", { verifier: cancelled.verifier }, 410);
    await page.goto(origin + "/");
    await title("Sign in to Astra FS");
    await page.locator("#primary").click();
    await title("You’re signed in");
    await page.locator("#primary").click();
    await title("Sign in to Astra FS");
    assert.deepEqual(issues, []);
    assert.deepEqual(await page.context().cookies(), []);
    console.log("Passkey, single-use invite, Mac and browser login, cancellation, redemption, session and revocation passed (" + titles.length + " views)");
  } finally { await browser.close(); }
}

async function local() {
  const server = createServer().listen(0, "127.0.0.1");
  await once(server, "listening");
  const port = server.address().port;
  await new Promise(done => server.close(done));
  const origin = "http://localhost:" + port;
  const invite = random();
  const path = await mkdtemp(join(tmpdir(), "astra-signin-"));
  const child = spawn(process.execPath, [
    "node_modules/wrangler/bin/wrangler.js", "dev", "--local", "--ip", "127.0.0.1",
    "--port", String(port), "--persist-to", path, "--inspector-port", "0",
    "--var", "ASTRA_ORIGIN:" + origin, "--var", "ASTRA_INVITE_HASH:" + hash(invite),
    "--var", "ASTRA_INVITE_UNTIL:" + (Math.floor(Date.now() / 1000) + 600),
  ], { env: { PATH: process.env.PATH, HOME: path, WRANGLER_SEND_METRICS: "false", WRANGLER_HIDE_BANNER: "true" },
       stdio: ["ignore", "pipe", "pipe"] });
  let output = "";
  for (const stream of [child.stdout, child.stderr]) stream.on("data", v => { output = (output + v).slice(-4096); });
  try {
    for (let n = 0; n < 100; n++) {
      if (child.exitCode !== null) throw new Error("Worker failed to start");
      const response = await fetch(origin).catch(() => null);
      if (response?.ok) break;
      await delay(120);
    }
    await exercise(origin, invite);
  } catch (e) {
    console.error(output.replaceAll(/[0-9a-f]{32,}/gi, "[redacted]"));
    throw e;
  } finally {
    if (child.exitCode === null && child.signalCode === null) {
      const ended = once(child, "close");
      child.kill("SIGTERM");
      await ended;
    }
    await rm(path, { recursive: true, force: true });
  }
}

if (import.meta.main) await local();
