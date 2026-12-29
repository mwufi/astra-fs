import { createHash, randomBytes } from "node:crypto";
import { constants, closeSync, fstatSync, fsyncSync, lstatSync, mkdirSync, openSync, realpathSync, writeFileSync } from "node:fs";
import { homedir } from "node:os";
import { join } from "node:path";

const hexHash = (s) => createHash("sha256").update(s).digest("hex");
export function requireOrigin(origin) {
  if (typeof origin !== "string" || !/^https:\/\/[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.workers\.dev$/.test(origin)) {
    throw new Error("Use the exact HTTPS workers.dev origin without a trailing slash.");
  }
  return origin;
}

// Only the digest and deadline go to the Worker. Never embed an invitation in
// the app bundle, release archive, browser link, process arguments or Git tree.
export function provision(origin, support = join(homedir(), "Library", "Application Support")) {
  requireOrigin(origin);
  let dir = realpathSync(support);
  for (const name of ["Astra FS", "SignIn"]) {
    dir = join(dir, name);
    try { mkdirSync(dir, { mode: 0o700 }); }
    catch (e) { if (e.code !== "EEXIST") throw e; }
    const info = lstatSync(dir);
    if (!info.isDirectory() || info.uid !== process.getuid() || (info.mode & 0o022) !== 0 || realpathSync(dir) !== dir) {
      throw new Error("Expected an owned, private directory.");
    }
  }
  const filename = join(dir, hexHash(origin) + ".invite");
  const fd = openSync(filename, constants.O_WRONLY | constants.O_NOFOLLOW | constants.O_CREAT | constants.O_EXCL, 0o600);
  try {
    const info = fstatSync(fd);
    if (!info.isFile() || info.uid !== process.getuid() || (info.mode & 0o077) || info.nlink !== 1) throw new Error("Unsafe invitation file.");
    const invite = randomBytes(32).toString("hex");
    writeFileSync(fd, invite + "\n", "ascii");
    fsyncSync(fd);
    return { hash: hexHash(invite), until: Math.floor(Date.now() / 1000) + 7 * 86400 };
  } finally { closeSync(fd); }
}

if (import.meta.main) {
  if (process.platform !== "darwin") throw new Error("Run on the Mac that will receive the invitation.");
  const result = provision(process.env.ASTRA_ORIGIN);
  process.stdout.write(JSON.stringify(result) + "\n");
}
