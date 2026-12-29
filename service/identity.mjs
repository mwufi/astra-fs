import {
  generateAuthenticationOptions, generateRegistrationOptions,
  verifyAuthenticationResponse, verifyRegistrationResponse,
} from "@simplewebauthn/server";

const hexID = /^[a-f0-9]{64}$/;
const utf8 = new TextEncoder();
const bytes = (n) => crypto.getRandomValues(new Uint8Array(n));
const hex = (data) => Array.from(data, (v) => v.toString(16).padStart(2, "0")).join("");
const digest = async (text) => hex(new Uint8Array(await crypto.subtle.digest("SHA-256", utf8.encode(text))));
const unpack = (text) => Uint8Array.from(text.match(/../g), (pair) => parseInt(pair, 16));
const base64 = (data) => btoa(String.fromCharCode(...data)).replaceAll("+", "-").replaceAll("/", "_").replace(/=+$/, "");
const id = (text) => typeof text === "string" && hexID.test(text);
const object = (v) => v && typeof v === "object" && !Array.isArray(v);

export class Invalid extends Error {
  constructor(status) { super("request declined"); this.status = status; }
}

function check(value, status = 400) {
  if (!value) throw new Invalid(status);
}

function fields(body, allowed) {
  check(object(body) && Object.keys(body).every((key) => allowed.includes(key)));
}

function description(row) {
  return { code: row.code, state: row.invite ? "register" : "login", expires: row.expires, interval: 3 };
}

// One small, private deployment. A transaction never crosses an await. Re-read
// state under the transaction after every asynchronous credential operation.
export class Identity {
  constructor(storage, env, clock = () => Math.floor(Date.now() / 1000)) {
    this.storage = storage;
    this.sql = storage.sql;
    this.clock = clock;
    this.env = env;
    this.rpID = new URL(env.ASTRA_ORIGIN).hostname;
    this.sql.exec(`
      CREATE TABLE IF NOT EXISTS requests(
        id TEXT PRIMARY KEY, code TEXT NOT NULL, invite TEXT, candidate TEXT,
        challenge TEXT, authorized TEXT, expires INTEGER NOT NULL
      );
      CREATE TABLE IF NOT EXISTS credentials(
        id TEXT PRIMARY KEY, account TEXT UNIQUE NOT NULL,
        publickey BLOB NOT NULL, counter INTEGER NOT NULL
      );
      CREATE TABLE IF NOT EXISTS redeemed(digest TEXT PRIMARY KEY);
      CREATE TABLE IF NOT EXISTS sessions(
        digest TEXT PRIMARY KEY, account TEXT NOT NULL, expires INTEGER NOT NULL
      );
      CREATE INDEX IF NOT EXISTS expire_requests ON requests(expires);
      CREATE INDEX IF NOT EXISTS expire_sessions ON sessions(expires);
    `);
  }

  row(query, ...params) { return this.sql.exec(query, ...params).toArray()[0]; }

  prune() {
    for (const table of ["requests", "sessions"]) {
      this.sql.exec("DELETE FROM " + table + " WHERE expires<=?", this.clock());
    }
  }

  nextExpiry() {
    return this.row("SELECT min(t) AS expiry FROM (SELECT min(expires) AS t FROM requests UNION ALL SELECT min(expires) FROM sessions)").expiry;
  }

  validInvite(hash) {
    check(id(hash) && hash === this.env.ASTRA_INVITE_HASH &&
      Number.isSafeInteger(Number(this.env.ASTRA_INVITE_UNTIL)) &&
      Number(this.env.ASTRA_INVITE_UNTIL) > this.clock() &&
      !this.row("SELECT 1 FROM redeemed WHERE digest=?", hash), 403);
  }

  async start(body) {
    fields(body, ["id", "invite"]);
    check(id(body.id));
    let invite = null;
    if (body.invite !== undefined) {
      check(id(body.invite), 403);
      invite = await digest(body.invite);
    }
    return this.storage.transactionSync(() => {
      if (invite) this.validInvite(invite);
      this.prune();
      check(!this.row("SELECT 1 FROM requests WHERE id=?", body.id), 409);
      check(this.row("SELECT count(*) AS n FROM requests").n < 512, 429);
      const code = String(crypto.getRandomValues(new Uint32Array(1))[0] % 1_000_000).padStart(6, "0");
      const expires = this.clock() + 300;
      this.sql.exec("INSERT INTO requests(id,code,invite,candidate,expires) VALUES(?,?,?,?,?)",
        body.id, code, invite, invite ? hex(bytes(16)) : null, expires);
      return description({ code, invite, expires });
    });
  }

  request(key, includeAuthorized = false) {
    check(id(key));
    const row = this.row("SELECT * FROM requests WHERE id=?", key);
    check(row && row.expires > this.clock(), 410);
    check(includeAuthorized || !row.authorized, 409);
    if (row.invite && !row.authorized) this.validInvite(row.invite);
    return row;
  }

  async options(body) {
    fields(body, ["id"]);
    const row = this.request(body.id);
    const common = { rpID: this.rpID, timeout: Math.min(120, row.expires - this.clock()) * 1000 };
    const options = row.invite ? await generateRegistrationOptions({
      ...common, rpName: "Astra FS", userID: unpack(row.candidate),
      userName: "Astra " + row.candidate.slice(0, 8), userDisplayName: "Astra FS",
      authenticatorSelection: { residentKey: "required", requireResidentKey: true, userVerification: "required" },
      attestationType: "none",
    }) : await generateAuthenticationOptions({ ...common, userVerification: "required" });
    this.storage.transactionSync(() => {
      const current = this.request(body.id);
      check(current.candidate === row.candidate && current.code === row.code && current.expires === row.expires, 409);
      this.sql.exec("UPDATE requests SET challenge=? WHERE id=?", options.challenge, row.id);
    });
    return { ...description(row), options };
  }

  async complete(body) {
    fields(body, ["id", "response"]);
    const row = this.request(body.id);
    check(row.challenge && !row.challenge.startsWith("used:"), 409);
    const response = body.response;
    const expected = {
      response, expectedChallenge: row.challenge, expectedOrigin: this.env.ASTRA_ORIGIN,
      expectedRPID: this.rpID, requireUserVerification: true,
    };
    // Consume the challenge even if verification fails. A second tab cannot
    // complete a concurrent login or resurrect a cancelled device request.
    const used = "used:" + row.challenge;
    this.sql.exec("UPDATE requests SET challenge=? WHERE id=?", used, row.id);
    let account, credential, nextCounter;
    try {
      check(object(response) && typeof response.id === "string" &&
        /^[A-Za-z0-9_-]{1,1400}$/.test(response.id) && response.rawId === response.id);
      if (row.invite) {
        const { verified, registrationInfo } = await verifyRegistrationResponse(expected);
        check(verified && registrationInfo?.userVerified && registrationInfo.credential.id === response.id);
        credential = registrationInfo.credential;
        account = row.candidate;
      } else {
        credential = this.row("SELECT * FROM credentials WHERE id=?", response.id);
        check(credential && response.response?.userHandle === base64(unpack(credential.account)));
        const { verified, authenticationInfo } = await verifyAuthenticationResponse({
          ...expected, credential: { id: credential.id, publicKey: new Uint8Array(credential.publickey), counter: credential.counter },
        });
        check(verified && authenticationInfo?.userVerified);
        nextCounter = authenticationInfo.newCounter;
        account = credential.account;
      }
    } catch { throw new Invalid(403); }
    return this.storage.transactionSync(() => {
      const current = this.request(body.id);
      check(current.challenge === used && current.code === row.code &&
        current.expires === row.expires && current.candidate === row.candidate, 409);
      if (row.invite) {
        this.validInvite(row.invite);
        check(!this.row("SELECT 1 FROM credentials WHERE id=?", credential.id), 409);
        this.sql.exec("INSERT INTO redeemed(digest) VALUES(?)", row.invite);
        this.sql.exec("INSERT INTO credentials(id,account,publickey,counter) VALUES(?,?,?,?)",
          credential.id, account, new Uint8Array(credential.publicKey).buffer, credential.counter);
      } else {
        const key = this.row("SELECT account,counter FROM credentials WHERE id=?", credential.id);
        check(key?.account === account && key.counter === credential.counter, 409);
        this.sql.exec("UPDATE credentials SET counter=? WHERE id=?", nextCounter, credential.id);
      }
      this.sql.exec("UPDATE requests SET authorized=? WHERE id=?", account, row.id);
      return { ok: true };
    });
  }

  async poll(body) {
    fields(body, ["verifier"]);
    check(id(body.verifier));
    const key = await digest(body.verifier);
    if (!this.request(key, true).authorized) return { pending: true };
    const token = hex(bytes(32));
    const hash = await digest(token);
    return this.storage.transactionSync(() => {
      const { authorized: account } = this.request(key, true);
      check(account, 409);
      const expires = this.clock() + 14 * 86400;
      this.sql.exec("DELETE FROM requests WHERE id=?", key);
      this.sql.exec("INSERT INTO sessions VALUES(?,?,?)", hash, account, expires);
      return { token, account, expires };
    });
  }

  async dispatch(route, body, auth) {
    if (route === "session" || route === "logout") {
      fields(body, []);
      check(typeof auth === "string" && /^Bearer [a-f0-9]{64}$/.test(auth), 401);
      const hash = await digest(auth.slice(7));
      const found = this.row("SELECT account,expires FROM sessions WHERE digest=?", hash);
      check(found?.expires > this.clock(), 401);
      if (route === "session") return found;
      this.sql.exec("DELETE FROM sessions WHERE digest=?", hash);
      return { ok: true };
    }
    check(auth == null);
    switch (route) {
      case "device": return this.start(body);
      case "poll": return this.poll(body);
      case "browser/options": return this.options(body);
      case "browser/complete": return this.complete(body);
      case "device/cancel":
      case "browser/cancel": {
        const native = route === "device/cancel";
        fields(body, [native ? "verifier" : "id"]);
        if (native) check(id(body.verifier));
        const key = native ? await digest(body.verifier) : body.id;
        this.request(key);
        this.sql.exec("DELETE FROM requests WHERE id=?", key);
        return { ok: true };
      }
      default: throw new Invalid(404);
    }
  }
}
