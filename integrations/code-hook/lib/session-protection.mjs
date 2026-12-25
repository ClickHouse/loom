// Durable, content-free state shared by one session lineage. Unlike hook caches,
// this state has no expiry, reset or best-effort write after private output.

import crypto from "node:crypto";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";

import { hookClient } from "./hook-client.mjs";
import { OFF_RECORD_KEEP_MS, readPrivateFile } from "./tmp-state.mjs";

const ROOT_ID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;
const VERSION = 1;
const defaultBase = () => path.join(os.homedir(), ".loom", "session-protection", "v1");

export class SessionProtectionUnavailable extends Error {
  constructor() {
    super("Session protection state could not be confirmed");
    this.name = "SessionProtectionUnavailable";
  }
}

function privateDirectory(directory) {
  // POSIX mode bits do not establish Windows DACL authority.
  if (process.platform === "win32" || typeof process.getuid !== "function") throw new SessionProtectionUnavailable();
  const st = fs.lstatSync(directory);
  if (!st.isDirectory() || st.isSymbolicLink() || (st.mode & 0o077) !== 0) throw new SessionProtectionUnavailable();
  if (typeof process.getuid === "function" && st.uid !== process.getuid()) throw new SessionProtectionUnavailable();
}

function syncDirectory(directory) {
  const fd = fs.openSync(directory, fs.constants.O_RDONLY | (fs.constants.O_NOFOLLOW ?? 0));
  try {
    fs.fsyncSync(fd);
  } finally {
    fs.closeSync(fd);
  }
}

function privateText(file) {
  if ((fs.lstatSync(file).mode & 0o077) !== 0) throw new SessionProtectionUnavailable();
  return readPrivateFile(file);
}

function location(root) {
  if (!root || typeof root.base !== "string" || !path.isAbsolute(root.base) || !ROOT_ID.test(root.id)) {
    throw new SessionProtectionUnavailable();
  }
  privateDirectory(root.base);
  const directory = path.join(root.base, root.id);
  privateDirectory(directory);
  const manifest = JSON.parse(privateText(path.join(directory, "root.json")));
  if (
    !manifest ||
    manifest.version !== VERSION ||
    manifest.id !== root.id ||
    Object.keys(manifest).sort().join(",") !== "id,version"
  ) {
    throw new SessionProtectionUnavailable();
  }
  return directory;
}

function durableCreate(file, value) {
  // Exclusive creation never truncates an existing security record.
  const fd = fs.openSync(file, fs.constants.O_WRONLY | fs.constants.O_CREAT | fs.constants.O_EXCL, 0o600);
  try {
    fs.writeFileSync(fd, value);
    fs.fsyncSync(fd);
  } finally {
    fs.closeSync(fd);
  }
  syncDirectory(path.dirname(file));
}

/** Create before any private result; the host binding owns lineage selection. */
export function createProtectionRoot({ base = defaultBase() } = {}) {
  try {
    if (!path.isAbsolute(base)) throw new SessionProtectionUnavailable();
    fs.mkdirSync(base, { recursive: true, mode: 0o700 });
    privateDirectory(base);
    const root = Object.freeze({ base, id: crypto.randomUUID() });
    const directory = path.join(base, root.id);
    fs.mkdirSync(directory, { mode: 0o700 });
    durableCreate(path.join(directory, "state"), "0\n");
    durableCreate(path.join(directory, "root.json"), JSON.stringify({ version: VERSION, id: root.id }));
    syncDirectory(base);
    if (sessionIsProtected(root)) throw new SessionProtectionUnavailable();
    return root;
  } catch {
    throw new SessionProtectionUnavailable();
  }
}

/** Unknown, damaged or inaccessible state suppresses automatic sends. */
export function sessionIsProtected(root) {
  try {
    const directory = location(root);
    return privateText(path.join(directory, "state")) !== "0\n";
  } catch {
    return true;
  }
}

/** Complete this durable write before exposing a mirrored response to its caller. */
export function protectSession(root) {
  try {
    const directory = location(root);
    // A missing record is unknown, never a clean session. Append-only state
    // also turns a partial write into protection rather than a false absence.
    const fd = fs.openSync(
      path.join(directory, "state"),
      fs.constants.O_WRONLY | fs.constants.O_APPEND | (fs.constants.O_NOFOLLOW ?? 0) | (fs.constants.O_NONBLOCK ?? 0),
    );
    try {
      const st = fs.fstatSync(fd);
      if (!st.isFile() || st.nlink !== 1 || (st.mode & 0o077) !== 0) throw new SessionProtectionUnavailable();
      if (typeof process.getuid === "function" && st.uid !== process.getuid()) throw new SessionProtectionUnavailable();
      if (fs.writeSync(fd, "1\n") !== 2) throw new SessionProtectionUnavailable();
      fs.fsyncSync(fd);
    } finally {
      fs.closeSync(fd);
    }
  } catch {
    throw new SessionProtectionUnavailable();
  }
}

function aliasKey(host, identity) {
  if (
    typeof host !== "string" ||
    !/^[a-z][a-z0-9-]{0,63}$/.test(host) ||
    typeof identity !== "string" ||
    !identity ||
    identity.length > 1024
  ) {
    throw new SessionProtectionUnavailable();
  }
  return crypto
    .createHash("sha256")
    .update(JSON.stringify([host, identity]))
    .digest("hex");
}

function aliasDirectory(base, create = false) {
  if (typeof base !== "string" || !path.isAbsolute(base)) throw new SessionProtectionUnavailable();
  privateDirectory(base);
  const directory = path.join(base, "aliases");
  if (create) fs.mkdirSync(directory, { recursive: true, mode: 0o700 });
  privateDirectory(directory);
  return directory;
}

function readAlias(file, key) {
  const record = JSON.parse(privateText(file));
  if (
    !record ||
    record.version !== VERSION ||
    record.identity !== key ||
    !ROOT_ID.test(record.root) ||
    Object.keys(record).sort().join(",") !== "identity,root,version"
  ) {
    throw new SessionProtectionUnavailable();
  }
  return record.root;
}

/** Bind only a verified host identity; an existing alias can never choose a new root. */
export function bindProtectionAlias(root, host, identity) {
  try {
    location(root);
    const key = aliasKey(host, identity);
    const directory = aliasDirectory(root.base, true);
    const file = path.join(directory, key + ".json");
    try {
      durableCreate(file, JSON.stringify({ version: VERSION, identity: key, root: root.id }));
    } catch (error) {
      if (error?.code !== "EEXIST" || readAlias(file, key) !== root.id) throw error;
      // Confirm another initializer's data before a caller relies on the alias.
      const fd = fs.openSync(file, fs.constants.O_RDONLY | (fs.constants.O_NOFOLLOW ?? 0));
      try {
        fs.fsyncSync(fd);
      } finally {
        fs.closeSync(fd);
      }
      syncDirectory(directory);
    }
    syncDirectory(root.base);
  } catch {
    throw new SessionProtectionUnavailable();
  }
}

/** A missing alias is distinct from a damaged record; neither creates state. */
export function findProtectionAlias(host, identity, { base = defaultBase() } = {}) {
  try {
    const key = aliasKey(host, identity);
    let id;
    try {
      const directory = aliasDirectory(base);
      id = readAlias(path.join(directory, key + ".json"), key);
    } catch (error) {
      if (error?.code === "ENOENT") return undefined;
      throw error;
    }
    const root = Object.freeze({ base, id });
    location(root);
    return root;
  } catch {
    throw new SessionProtectionUnavailable();
  }
}

/** Resume resolves existing state only; absent history never initializes clean state. */
export function protectionForAlias(host, identity, options) {
  const root = findProtectionAlias(host, identity, options);
  if (!root) throw new SessionProtectionUnavailable();
  return root;
}

// --- the session rule -----------------------------------------------------------
// A session that saw a mirrored answer (`mirrored: true`) sends nothing more on its
// own: its hooks send only the run ledger's mark (lib/off-record-gate.mjs), while the
// calls the agent makes go on. The flag lives in the root its sessions share: a
// subagent's hooks name the session's own id, a resume or a compaction keeps it, a
// fork binds the root of the session it was forked from, and a child started from
// the session's shell (`claude -p`) binds the root PROTECTION_ENV names, which the
// start hook exports to that shell. A platform that keeps no root (Windows) flags
// nothing: a mirrored answer to a hook is then withheld instead.

/** The variable naming a session's root to the processes its hooks start and to
 *  the children started from its shell. */
export const PROTECTION_ENV = "LOOM_SESSION_PROTECTION";

/** What a flagged session says once. */
export const PROTECTED_LINE =
  "Loom keeps nothing from this session automatically. Ask the agent to save a note or decision to your own memories.";

/** The notice that says PROTECTED_LINE once for `session` (lib/attention.mjs). */
export const protectedNotice = (session) => ({
  priority: 2,
  key: `session-protected:${identityOf(session)}`,
  text: PROTECTED_LINE,
  once: true,
  machine: true,
});

const HOST = /^[a-z][a-z0-9-]{0,63}$/;

/** The host whose session a hook payload names: the code hook's client, else the hook's. */
export const protectionHost = (payload) => (HOST.test(String(payload?.client ?? "")) ? payload.client : hookClient());

/** sessionProtection of the session a hook payload names. */
export const payloadProtection = (payload, options) =>
  sessionProtection(protectionHost(payload), String(payload?.session_id ?? ""), options);

/** Whether this platform keeps a root (POSIX mode bits and owners). */
export const protectionKept = (platform = process.platform) =>
  platform !== "win32" && typeof process.getuid === "function";

const identityOf = (session) => String(session ?? "").toLowerCase();

/** The root `env` names, or null; a value that is no root reads as damaged state. */
function envRoot(env, base) {
  const id = String(env?.[PROTECTION_ENV] ?? "").trim();
  return id ? Object.freeze({ base, id }) : null;
}

/** The protection of `session` under `host`: {root, protected}. The root is its
 *  alias's, else the one the environment names (a child of a session's shell); a
 *  session with neither has no state, since its start kept none, and is not
 *  flagged. A damaged alias or root reads flagged. */
export function sessionProtection(host, session, { env = process.env, base = defaultBase() } = {}) {
  if (!protectionKept()) return { root: null, protected: false };
  let root;
  try {
    root = session ? findProtectionAlias(host, identityOf(session), { base }) : undefined;
  } catch {
    return { root: null, protected: true };
  }
  root ??= envRoot(env, base);
  return root ? { root, protected: sessionIsProtected(root) } : { root: null, protected: false };
}

/** At a session's start, bind its alias before any read: to its own root where it
 *  has one (a resume, a compaction), else to the root the environment names (a
 *  child of a session's shell), else to the root of the first of `parents` that has
 *  one (the session a fork was made from, then its lineage), else to a new root.
 *  {root, protected}; root null where none is kept, and flagged when the state
 *  could not be confirmed. */
export function startProtection(host, session, { parents = [], env = process.env, base = defaultBase() } = {}) {
  if (!protectionKept() || !session) return { root: null, protected: false };
  try {
    const own = findProtectionAlias(host, identityOf(session), { base });
    if (own) return { root: own, protected: sessionIsProtected(own) };
    let root = envRoot(env, base);
    for (const parent of parents) {
      if (root) break;
      if (parent && identityOf(parent) !== identityOf(session))
        root = findProtectionAlias(host, identityOf(parent), { base });
    }
    root ??= createProtectionRoot({ base });
    bindProtectionAlias(root, host, identityOf(session));
    return { root, protected: sessionIsProtected(root) };
  } catch {
    return { root: null, protected: true };
  }
}

/** Flag `session` under `host`: its root (sessionProtection's), else a new root
 *  bound to it. The root, durably flagged before the caller shows a mirrored
 *  answer; null when it could not be kept. */
export function flagSession(host, session, { env = process.env, base = defaultBase() } = {}) {
  if (!protectionKept()) return null;
  try {
    let { root } = sessionProtection(host, session, { env, base });
    if (!root) {
      if (!session) return null;
      root = createProtectionRoot({ base });
      bindProtectionAlias(root, host, identityOf(session));
    }
    if (!sessionIsProtected(root)) protectSession(root);
    return root;
  } catch {
    return null;
  }
}

/** Whether the root `env` names is flagged; false where it names none. */
export function envProtected(env = process.env, { base = defaultBase() } = {}) {
  const root = envRoot(env, base);
  return Boolean(root) && sessionIsProtected(root);
}

/** Whether a Loom tool's answer as a hook payload holds it (`tool_response`: text,
 *  content blocks or an object) carries the flag: the server puts `mirrored: true`
 *  first in a flagged answer, and before its text as a block of its own. */
export function mirroredAnswer(response, depth = 0) {
  if (response === null || response === undefined || depth > 4) return false;
  if (typeof response === "string") return /^\s*\{\s*"mirrored"\s*:\s*true\b/.test(response);
  if (Array.isArray(response)) return response.some((block) => mirroredAnswer(block?.text ?? block, depth + 1));
  if (typeof response !== "object") return false;
  if (response.mirrored === true) return true;
  return [response.structuredContent, response.content, response.result, response.text].some((part) =>
    mirroredAnswer(part, depth + 1),
  );
}

const SWEEP_EVERY_MS = 24 * 60 * 60 * 1000;

/** Remove the state of sessions never flagged, once a day at most: an alias older
 *  than `keepMs` whose root reads unflagged, then an unflagged root as old that no
 *  alias names. A flagged or damaged root, and every alias that names one, is
 *  kept whatever its age; while any alias cannot be read, no root is removed. A
 *  session resumed after its state went reads as one with no state: unflagged.
 *  The number of entries removed. */
export function sweepProtection({ base = defaultBase(), now = Date.now(), keepMs = OFF_RECORD_KEEP_MS } = {}) {
  if (!protectionKept()) return 0;
  const marker = path.join(base, "swept");
  try {
    privateDirectory(base);
    if (now - fs.lstatSync(marker).mtimeMs < SWEEP_EVERY_MS) return 0;
  } catch (error) {
    if (error?.code !== "ENOENT") return 0;
  }
  try {
    fs.writeFileSync(marker, "", { mode: 0o600 });
    fs.utimesSync(marker, new Date(now), new Date(now));
  } catch {
    return 0;
  }
  const old = (file) => {
    try {
      return now - fs.lstatSync(file).mtimeMs > keepMs;
    } catch {
      return false;
    }
  };
  const unflagged = (id) => {
    try {
      return privateText(path.join(location(Object.freeze({ base, id })), "state")) === "0\n";
    } catch {
      return false;
    }
  };
  let removed = 0;
  let unread = false;
  const named = new Set();
  let directory = "";
  let names = [];
  try {
    directory = aliasDirectory(base);
    names = fs.readdirSync(directory);
  } catch {
    names = [];
  }
  for (const name of names) {
    const file = path.join(directory, name);
    let id;
    try {
      id = readAlias(file, name.replace(/\.json$/, ""));
    } catch {
      unread = true;
      continue;
    }
    if (old(file) && unflagged(id)) {
      try {
        fs.unlinkSync(file);
        removed += 1;
        continue;
      } catch {
        /* still there: it names its root */
      }
    }
    named.add(id);
  }
  if (unread) return removed;
  let roots = [];
  try {
    roots = fs.readdirSync(base).filter((id) => ROOT_ID.test(id) && !named.has(id));
  } catch {
    roots = [];
  }
  for (const id of roots) {
    if (!old(path.join(base, id, "state")) || !unflagged(id)) continue;
    try {
      fs.rmSync(path.join(base, id), { recursive: true });
      removed += 1;
    } catch {
      /* kept: the next sweep tries again */
    }
  }
  return removed;
}
