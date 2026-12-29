import { Identity, Invalid } from "./identity.mjs";

const pages = new Map([
  ["/", "/index.html"], ["/sign-in", "/index.html"],
  ["/app.js", "/app.js"], ["/ui.css", "/ui.css"], ["/icon.svg", "/icon.svg"],
]);
const routes = new Set(["device", "device/cancel", "browser/options", "browser/complete", "browser/cancel", "poll", "session", "logout"]);
const maxBody = 32 * 1024;

function finish(response) {
  const headers = new Headers(response.headers);
  headers.set("Cache-Control", "private, no-store");
  headers.set("Content-Security-Policy", "default-src 'none'; connect-src 'self'; script-src 'self'; style-src 'self'; img-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'");
  headers.set("Referrer-Policy", "no-referrer");
  headers.set("Cross-Origin-Resource-Policy", "same-origin");
  headers.set("Cross-Origin-Opener-Policy", "same-origin");
  headers.set("Permissions-Policy", "camera=(), microphone=(), geolocation=(), publickey-credentials-get=(self), publickey-credentials-create=(self)");
  headers.set("X-Content-Type-Options", "nosniff");
  headers.set("X-Frame-Options", "DENY");
  headers.set("X-Robots-Tag", "noindex, nofollow");
  headers.set("Strict-Transport-Security", "max-age=31536000");
  return new Response(response.body, { status: response.status, headers });
}

function error(status) {
  return Response.json({ error: status === 429 ? "slow_down" : "unavailable" }, { status });
}

async function limitedBody(request) {
  if (Number(request.headers.get("content-length")) > maxBody) throw new Invalid(413);
  if (!request.body) throw new Invalid(400);
  const reader = request.body.getReader();
  const bytes = new Uint8Array(maxBody);
  let n = 0;
  while (true) {
    const { done, value } = await reader.read();
    if (done) return bytes.slice(0, n);
    if (n + value.length > maxBody) {
      void reader.cancel().catch(() => {});
      throw new Invalid(413);
    }
    bytes.set(value, n);
    n += value.length;
  }
}

async function handle(request, env) {
  const url = new URL(request.url);
  if (url.origin !== env.ASTRA_ORIGIN || url.search ||
      (url.protocol !== "https:" && url.hostname !== "localhost")) return error(404);
  if (pages.has(url.pathname)) {
    if (!["GET", "HEAD"].includes(request.method)) return error(405);
    const asset = new URL(pages.get(url.pathname), url);
    return env.ASSETS.fetch(new Request(asset, { method: request.method }));
  }
  const route = url.pathname.slice(4);
  if (!url.pathname.startsWith("/v1/") || !routes.has(route)) return error(404);
  if (request.method !== "POST") return error(405);
  const origin = request.headers.get("origin");
  if ((origin !== null || route.startsWith("browser/")) && origin !== url.origin) return error(403);
  if (!/^application\/json(?:\s*;\s*charset=utf-8)?$/i.test(request.headers.get("content-type") || "")) return error(415);
  const key = request.headers.get("cf-connecting-ip") || "local";
  if (!(await env.REQUESTS.limit({ key })).success ||
      (route === "device" && !(await env.STARTS.limit({ key })).success)) return error(429);

  const body = await limitedBody(request);
  const headers = new Headers({ "Content-Type": "application/json" });
  if (request.headers.has("authorization")) headers.set("authorization", request.headers.get("authorization"));
  const state = env.ACCOUNTS.getByName(url.origin + "/" + (env.ASTRA_REALM || "private"));
  return state.fetch(new Request(url, { method: "POST", body, headers }));
}

export default {
  async fetch(request, env) {
    try { return finish(await handle(request, env)); }
    catch (e) { return finish(error(e instanceof Invalid ? e.status : 503)); }
  },
};

export class AstraAccounts {
  constructor(ctx, env) {
    this.storage = ctx.storage;
    this.identity = new Identity(this.storage, env);
  }

  async fetch(request) {
    try {
      const route = new URL(request.url).pathname.slice(4);
      const body = await request.json().catch(() => { throw new Invalid(400); });
      if (route === "device" || route === "poll") {
        const next = Date.now() + 300_000;
        const alarm = await this.storage.getAlarm();
        if (alarm === null || alarm > next) await this.storage.setAlarm(next);
      }
      const reply = await this.identity.dispatch(route, body, request.headers.get("authorization"));
      return Response.json(reply, { status: reply.pending ? 202 : 200 });
    } catch (e) { return error(e instanceof Invalid ? e.status : 503); }
  }

  async alarm() {
    this.identity.prune();
    const expiry = this.identity.nextExpiry();
    if (expiry !== null) await this.storage.setAlarm(Math.max(Date.now() + 1000, expiry * 1000));
  }
}
