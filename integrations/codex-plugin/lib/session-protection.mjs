// Durable, content-free state shared by one session lineage: a root that says
// whether the lineage saw a mirrored answer, and the aliases that bind each
// host's sessions to it. A flag is written durably before the answer that set it
// is shown, and is never reset. The state of a lineage never flagged is removed
// once none of its sessions has started for OFF_RECORD_KEEP_MS (sweepProtection).
// Where a root cannot be bound or flagged, a hold in the temp directory, a
// best-effort write, keeps the session flagged for its later hooks
// (protectionHoldPath).

import crypto from "node:crypto";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";

import { hookClient } from "./hook-client.mjs";
import { OFF_RECORD_KEEP_MS, readPrivateFile, tmpStatePath, writeJsonFile } from "./tmp-state.mjs";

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

const HOST = /^[a-z][a-z0-9-]{0,63}$/;

function aliasKey(host, identity) {
  if (
    typeof host !== "string" ||
    !HOST.test(host) ||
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

// --- the session rule -----------------------------------------------------------
// A session that saw a mirrored answer (`mirrored: true`) sends nothing more on its
// own: its hooks send only the run ledger's mark (lib/off-record-gate.mjs), while the
// calls the agent makes go on. The flag lives in the root its sessions share: a
// subagent's hooks name the session's own id, a resume or a compaction keeps it, a
// fork binds the root of the session it was forked from, and a child started from
// the session's shell (`claude -p`) binds the root PROTECTION_ENV names, which the
// start hook exports to that shell. A new binding is flagged when a session it
// descends from is flagged, cannot be read or is unknown. A hook process whose
// environment names a root that is flagged or cannot be read was started from a
// flagged session's shell, so it flags its own session (lib/loom-client.mjs): that
// covers a session resumed there, which keeps a root of its own. The other way too:
// what such a session answers lands in the transcript of the session whose shell
// started it, so a hook of a flagged session flags the root its host's environment
// named (flagRoot), which the processes it starts get in SHELL_ROOT_ENV. A session
// whose root could not be bound or flagged is held by a file in the temp directory
// instead (protectionHoldPath), which its later hook processes read: the host starts
// them, so they see no environment its start sets. A platform that keeps no root
// (Windows) flags nothing: a mirrored answer to a hook is then withheld instead.

/** The variable naming a session's root to the processes its hooks start and to
 *  the children started from its shell. Not LOOM_SESSION_PROTECTION, the CLI's
 *  declaration, which a host sets to `v1`. */
export const PROTECTION_ENV = "LOOM_SESSION_PROTECTION_ROOT";

/** The variable naming, to the processes a hook starts, the root PROTECTION_ENV
 *  named in its host's environment: that of the session from whose shell the host
 *  was started, which a hook replaces with its own session's root. */
export const SHELL_ROOT_ENV = "LOOM_SESSION_PROTECTION_SHELL_ROOT";

/** PROTECTION_ENV's value for a session whose state could not be kept: it names
 *  no root, so a process or child that reads it reads damaged state, flagged. */
export const UNKEPT_ROOT = "unkept";

/** Whether `name` is a value PROTECTION_ENV may hold: a root's id or UNKEPT_ROOT. */
export const isRootName = (name) => name === UNKEPT_ROOT || ROOT_ID.test(name);

/** What a flagged session says once. */
export const PROTECTED_LINE =
  "Loom keeps nothing from this session automatically. Ask the agent to save a note or decision to your own memories.";

/** What a start whose state could not be kept says instead, at every start: why,
 *  what the state directory needs, and the doctor, which names a record that is
 *  damaged rather than open to others. `held` says whether the session's hold was
 *  written, so that its later hooks keep nothing either. */
export function unkeptNotice(held) {
  const outcome = held
    ? ", so it keeps nothing from this session automatically"
    : " or in the temp directory, so this session's later hooks may still send what it reads";
  return {
    priority: 2,
    key: "session-protection-unkept",
    always: true,
    text:
      `Loom could not keep this session's state in ~/.loom/session-protection/v1${outcome}. ` +
      "Fix: that directory and each one in it must be yours, writable and private (chmod 700); " +
      "`loom doctor --client` names the entry to fix.",
  };
}

/** The notice that says PROTECTED_LINE once for `session` (lib/attention.mjs). */
export const protectedNotice = (session) => ({
  priority: 2,
  key: `session-protected:${identityOf(session)}`,
  text: PROTECTED_LINE,
  once: true,
  machine: true,
});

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

/** `$TMPDIR/loom-protecthold-<12 hex>.hold.json`: while it exists, `session` reads
 *  flagged whatever its root says. Written where a start binds a flagged alias,
 *  before its first write there, and where a root could not be bound or flagged;
 *  dated again at each start of the session. Two extensions, swept as an offhold
 *  file is (lib/tmp-state.mjs). */
export const protectionHoldPath = (session, { tmp = os.tmpdir() } = {}) =>
  tmpStatePath("protecthold", identityOf(session), { ext: ".hold.json", tmp });

/** Whether `session` has a hold; one whose presence cannot be read counts. */
function protectionHeld(session, tmp) {
  if (!session) return false;
  try {
    fs.lstatSync(protectionHoldPath(session, { tmp }));
    return true;
  } catch (error) {
    return error?.code !== "ENOENT";
  }
}

/** Hold `session`. Its transcript is named only when the file exists now, so the
 *  sweep never removes the hold of a session whose host has not written one yet.
 *  False when it could not be written. */
function holdSession(session, { tmp, transcript = "", now = Date.now() }) {
  if (!session) return false;
  const named = transcript && fs.existsSync(transcript) ? transcript : "";
  return writeJsonFile(protectionHoldPath(session, { tmp }), {
    v: 1,
    session: identityOf(session),
    transcript: named,
    at_ms: now,
  });
}

/** The protection of `session` under `host`: {root, protected}. The root is its
 *  alias's, else the one the environment names (a child of a session's shell); a
 *  session with neither has no state, since its start kept none, and is not
 *  flagged unless it is held. A damaged alias or root reads flagged. */
export function sessionProtection(host, session, { env = process.env, base = defaultBase(), tmp = os.tmpdir() } = {}) {
  if (!protectionKept()) return { root: null, protected: false };
  let root;
  try {
    root = session ? findProtectionAlias(host, identityOf(session), { base }) : undefined;
  } catch {
    return { root: null, protected: true };
  }
  root ??= envRoot(env, base);
  return { root, protected: protectionHeld(session, tmp) || (root !== null && sessionIsProtected(root)) };
}

/** The roots of the sessions a starting one descends from: the one `env` names (a
 *  child of a session's shell), then those of `parents` (the session a fork was
 *  made from, then its lineage). `flagged` when one of them reads flagged, cannot
 *  be read or is held: a held session may have no root at all. */
function ancestorRoots(host, parents, env, base, tmp) {
  const finds = [() => envRoot(env, base), ...parents.map((p) => () => findProtectionAlias(host, p, { base }))];
  const roots = [];
  let flagged = parents.some((p) => protectionHeld(p, tmp));
  for (const find of finds) {
    try {
      const root = find();
      if (root) {
        location(root);
        roots.push(root);
        flagged ||= sessionIsProtected(root);
      }
    } catch {
      flagged = true;
    }
  }
  return { roots, flagged };
}

/** At a session's start, bind its alias before any read: to its own root where it
 *  has one (a resume, a compaction, which dates the alias again), else to the first
 *  of ancestorRoots, else to a new root. A held session's hold is dated again, as an
 *  alias is, and its own root is flagged then, so the forks and children that bind
 *  it read it flagged. A new binding is flagged when the session is held, when an
 *  ancestor is flagged (ancestorRoots), and for a fork (`forked`) of an unknown
 *  session (`parents` names no other): what the session carries may be a flagged
 *  one's. The root goes in `env` as PROTECTION_ENV (protectionName), for this
 *  process's requests and the processes it starts. {root, protected}; root null
 *  where none is kept. A start whose state could not be kept holds the session
 *  (`transcript` names it for the sweep) and is flagged, with `unkept`, the notice
 *  it shows. */
export function startProtection(
  host,
  session,
  {
    parents = [],
    forked = false,
    transcript = "",
    env = process.env,
    base = defaultBase(),
    tmp = os.tmpdir(),
    now = Date.now(),
  } = {},
) {
  if (!protectionKept() || !session) return { root: null, protected: false };
  const held = protectionHeld(session, tmp);
  if (held) redate(protectionHoldPath(session, { tmp }), now);
  const hold = () => held || holdSession(session, { tmp, transcript, now });
  const protection = bindStart(host, identityOf(session), { parents, forked, env, base, tmp, held, hold, now });
  env[PROTECTION_ENV] = protectionName(protection);
  return protection;
}

/** startProtection's binding of `session`, an identity. */
function bindStart(host, session, { parents, forked, env, base, tmp, held, hold, now }) {
  try {
    const own = findProtectionAlias(host, session, { base });
    if (own) {
      redate(path.join(base, "aliases", `${aliasKey(host, session)}.json`), now);
      if (held && !sessionIsProtected(own)) protectSession(own);
      return { root: own, protected: sessionIsProtected(own) };
    }
    const named = [...new Set(parents.map(identityOf))].filter((p) => p && p !== session);
    const { roots, flagged: inherited } = ancestorRoots(host, named, env, base, tmp);
    const flagged = held || inherited || (forked && !named.length);
    // Held before the first write, so a start stopped part way still reads flagged.
    if (flagged) hold();
    const root = roots[0] ?? createProtectionRoot({ base });
    // Flagged before the alias names it: no alias names a root that should be flagged and is not.
    if (flagged && !sessionIsProtected(root)) protectSession(root);
    bindProtectionAlias(root, host, session);
    return { root, protected: sessionIsProtected(root) };
  } catch {
    return { root: null, protected: true, unkept: unkeptNotice(hold()) };
  }
}

/** Date a session's alias or hold `file` from `now`: the sweeps count its days from
 *  its session's last start. A file it cannot date keeps its age. */
function redate(file, now) {
  const at = new Date(now);
  try {
    fs.lutimesSync(file, at, at);
  } catch {
    /* dated from the start that wrote it */
  }
}

/** PROTECTION_ENV's value for startProtection's answer: its root's id, UNKEPT_ROOT
 *  where its state could not be kept, "" where none is kept. */
export const protectionName = ({ root, protected: flagged }) => root?.id ?? (flagged ? UNKEPT_ROOT : "");

/** Flag `session` under `host`: its root (sessionProtection's), else, for a
 *  session with no state at all, a new root bound to it. The root, durably
 *  flagged before the caller shows a mirrored answer; null when it could not be
 *  kept, and the session is then held, so its later hooks read it flagged all the
 *  same. A session whose state cannot be read, or that is held already, gets no
 *  second root: its alias could not name one. */
export function flagSession(host, session, { env = process.env, base = defaultBase(), tmp = os.tmpdir() } = {}) {
  if (!protectionKept()) return null;
  try {
    const state = sessionProtection(host, session, { env, base, tmp });
    let { root } = state;
    if (!root) {
      if (!session || state.protected) throw new SessionProtectionUnavailable();
      root = createProtectionRoot({ base });
      bindProtectionAlias(root, host, identityOf(session));
    }
    if (!sessionIsProtected(root)) protectSession(root);
    return root;
  } catch {
    // A hold already there keeps the transcript it names, which the stale sweep reads.
    if (!protectionHeld(session, tmp)) holdSession(session, { tmp });
    return null;
  }
}

/** Whether the root `env` names is flagged; false where it names none. */
export function envProtected(env = process.env, { base = defaultBase() } = {}) {
  const root = envRoot(env, base);
  return Boolean(root) && sessionIsProtected(root);
}

/** Flag the root that `name`, a value PROTECTION_ENV held, names. True once it reads
 *  flagged, as a name that is no root or a root that cannot be read does already;
 *  false where the flag could not be kept. */
export function flagRoot(name, { base = defaultBase() } = {}) {
  if (!protectionKept()) return false;
  const root = Object.freeze({ base, id: name });
  try {
    if (!sessionIsProtected(root)) protectSession(root);
    return true;
  } catch {
    return false;
  }
}

const SWEEP_EVERY_MS = 24 * 60 * 60 * 1000;

/** Remove the state of sessions never flagged, once a day at most: the aliases of
 *  an unflagged root once each of them is older than `keepMs` (a start dates its
 *  session's alias again), then that root. A root and its aliases go together, so
 *  no session loses its alias while another still binds its root. A flagged or
 *  damaged root, and every alias that names one, is kept whatever its age. An
 *  alias that cannot be read is kept, and does not keep a root: its session reads
 *  flagged whatever the root it may name holds. A root no alias names is never
 *  removed: the SDK's SessionProtection keeps its roots in the same directory
 *  and binds them with no alias. A session resumed after its state went reads as
 *  one with no state: unflagged. The number of entries removed. */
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
  let directory = "";
  let names = [];
  try {
    directory = aliasDirectory(base);
    names = fs.readdirSync(directory);
  } catch {
    names = [];
  }
  const aliases = [];
  for (const name of names) {
    const file = path.join(directory, name);
    try {
      aliases.push([file, readAlias(file, name.replace(/\.json$/, ""))]);
    } catch {
      /* kept: its session reads flagged */
    }
  }
  // The roots kept, with every alias that names them: a flagged or damaged one, and one a young alias names.
  const named = new Set(aliases.filter(([file, id]) => !old(file) || !unflagged(id)).map(([, id]) => id));
  // The roots whose aliases this pass removed.
  const freed = new Set();
  for (const [file, id] of aliases) {
    if (named.has(id)) continue;
    try {
      fs.unlinkSync(file);
      removed += 1;
      freed.add(id);
    } catch {
      named.add(id); // still there: it names its root
    }
  }
  for (const id of freed) {
    if (named.has(id) || !old(path.join(base, id, "state")) || !unflagged(id)) continue;
    try {
      fs.rmSync(path.join(base, id), { recursive: true });
      removed += 1;
    } catch {
      /* left in place: with no alias naming it, no later sweep removes it */
    }
  }
  return removed;
}
