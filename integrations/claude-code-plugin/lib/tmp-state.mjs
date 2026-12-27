// The small state files hooks keep in $TMPDIR between invocations: per
// session (a cursor, a dedupe set, a once-per-session marker) or per server
// scope (a cached answer). One naming rule for all of them:
// `loom-<kind>-<first 12 hex of sha1(key)><ext>`, so a session id or a URL
// never reaches the file system as a path component.
//
// Reads return the fallback and writes return false on any error: a hook
// that cannot keep state behaves as on its first run.
//
// Every write goes through writePrivateFile: these files can hold prompt and
// reply text, and their names are predictable in a shared tmp dir.

import crypto from "node:crypto";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";

/** `$TMPDIR/loom-<kind>-<sha1(key)[0:12]><ext>`. */
export function tmpStatePath(kind, key, { ext = ".json", tmp = os.tmpdir() } = {}) {
  const h = crypto
    .createHash("sha1")
    .update(String(key ?? ""))
    .digest("hex")
    .slice(0, 12);
  return path.join(tmp, `loom-${kind}-${h}${ext}`);
}

/** The per-session state file of `kind`; a missing id shares "nosession". */
export function sessionStatePath(kind, sessionId, opts = {}) {
  return tmpStatePath(kind, String(sessionId || "nosession"), opts);
}

/** A hook's per-session object: {} when there is none, or it does not parse
 *  as a plain object. */
export function readSessionState(kind, sessionId, opts = {}) {
  const v = readJsonFile(sessionStatePath(kind, sessionId, opts), {});
  return v && typeof v === "object" && !Array.isArray(v) ? v : {};
}

/** Best effort: when tmp is not writable the next call starts from {}. */
export function writeSessionState(kind, sessionId, value, opts = {}) {
  return writeJsonFile(sessionStatePath(kind, sessionId, opts), value);
}

// How many times a path is opened when its file has a second link, or had none
// left because it was removed after the open.
const OPEN_TRIES = 4;
const pause = (ms) => Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, ms);

/** The text of `file`. Throws when the path is a symlink, not a regular file, a
 *  hard link that stays, or owned by another user, like writePrivateFile: a
 *  planted file is not our state. A second link, which may be a writer's
 *  temporary name (lib/write-spool.mjs mergeBack), is looked at again a few
 *  times before it throws ELINKED. */
export function readPrivateFile(file) {
  const c = fs.constants;
  for (let tries = 1; ; tries += 1) {
    const fd = fs.openSync(file, c.O_RDONLY | (c.O_NOFOLLOW ?? 0) | (c.O_NONBLOCK ?? 0));
    try {
      const st = fs.fstatSync(fd);
      if (!st.isFile()) throw new Error(`${file} is not a regular file`);
      if (st.nlink !== 1) {
        if (tries < OPEN_TRIES) {
          pause(10);
          continue;
        }
        throw Object.assign(new Error(`${file} has other hard links`), { code: "ELINKED" });
      }
      if (typeof process.getuid === "function" && st.uid !== process.getuid()) {
        throw new Error(`${file} belongs to another user`);
      }
      return fs.readFileSync(fd, "utf8");
    } finally {
      fs.closeSync(fd);
    }
  }
}

/** Set `file`'s mtime to now, with readPrivateFile's checks; true when done.
 *  Opened for writing: Windows sets a file's times only through a handle
 *  that may write. */
export function touchPrivateFile(file) {
  try {
    const c = fs.constants;
    const fd = fs.openSync(file, c.O_RDWR | (c.O_NOFOLLOW ?? 0) | (c.O_NONBLOCK ?? 0));
    try {
      const st = fs.fstatSync(fd);
      if (!st.isFile() || st.nlink !== 1) return false;
      if (typeof process.getuid === "function" && st.uid !== process.getuid()) return false;
      const now = new Date();
      fs.futimesSync(fd, now, now);
      return true;
    } finally {
      fs.closeSync(fd);
    }
  } catch {
    return false;
  }
}

/** The parsed JSON in `file`, or `fallback` when it is missing, malformed or not ours. */
export function readJsonFile(file, fallback = {}) {
  try {
    const v = JSON.parse(readPrivateFile(file));
    return v === null || v === undefined ? fallback : v;
  } catch {
    return fallback;
  }
}

/** Write (or append) `text` to `file` with mode 0600.
 *  Throws, changing nothing, when the path is a symlink, not a regular file, a
 *  hard link, or owned by another user: someone else may have planted it in a
 *  shared tmp dir. A file removed, or with a second link, at the check is
 *  opened again a few times, then throws EREMOVED or ELINKED. With `whole`, a
 *  write the system cut short throws ESHORT, its part left in the file, instead
 *  of going on after it, and one whose file is no longer at `file` once it is
 *  written throws EMOVED. */
export function writePrivateFile(file, text, { append = false, whole = false } = {}) {
  const c = fs.constants;
  // No O_TRUNC: truncate only after the checks, so a planted hard link to a
  // file of ours is refused before it is emptied. O_NONBLOCK so a planted
  // FIFO fails the open instead of hanging the hook.
  const flags = c.O_WRONLY | c.O_CREAT | (append ? c.O_APPEND : 0) | (c.O_NOFOLLOW ?? 0) | (c.O_NONBLOCK ?? 0);
  let why = "EREMOVED";
  for (let tries = 1; tries <= OPEN_TRIES; tries += 1) {
    const fd = fs.openSync(file, flags, 0o600);
    try {
      const st = fs.fstatSync(fd);
      if (!st.isFile()) throw new Error(`${file} is not a regular file`);
      // No links left: the path was removed or renamed over after the open (a
      // sweep took the file), so a write would go nowhere. Open the path again.
      if (st.nlink === 0) {
        why = "EREMOVED";
        continue;
      }
      // A second link may be a writer's temporary name, which it removes in a
      // moment (lib/write-spool.mjs mergeBack): look again, and refuse a link that stays.
      if (st.nlink !== 1) {
        why = "ELINKED";
        if (tries < OPEN_TRIES) pause(10);
        continue;
      }
      if (typeof process.getuid === "function" && st.uid !== process.getuid()) {
        throw new Error(`${file} belongs to another user`);
      }
      // An existing file keeps its mode on open; tighten it.
      fs.fchmodSync(fd, 0o600);
      if (!append) fs.ftruncateSync(fd, 0);
      // writeSync may write fewer bytes than given (a full disk): write them all or throw.
      let done = fs.writeSync(fd, text);
      const bytes = Buffer.from(text);
      if (whole && done < bytes.length) throw Object.assign(new Error(`${file} took a part`), { code: "ESHORT" });
      while (done < bytes.length) {
        const n = fs.writeSync(fd, bytes, done, bytes.length - done);
        if (!(n > 0)) throw new Error(`${file} took no more bytes`);
        done += n;
      }
      if (whole) {
        // Before the close: a file open here keeps its inode number, so no later file can have it.
        const at = fs.statSync(file, { throwIfNoEntry: false });
        if (at?.dev !== st.dev || at.ino !== st.ino)
          throw Object.assign(new Error(`${file} moved`), { code: "EMOVED" });
      }
      return;
    } finally {
      fs.closeSync(fd);
    }
  }
  throw Object.assign(
    new Error(why === "ELINKED" ? `${file} has other hard links` : `${file} was removed again and again while opened`),
    { code: why },
  );
}

/** The lines of `file`, [] when it is missing or not ours. */
export function fileLines(file) {
  try {
    return readPrivateFile(file).split("\n").filter(Boolean);
  } catch {
    return [];
  }
}

/** This user's regular files in `tmp` whose name matches one of `res`, as
 *  {name, file, st}, from one listing: a link, a hard link or another user's
 *  file is left alone. */
export function ownFiles(tmp, ...res) {
  return listOwn(tmp, res, false);
}

/** ownFiles, with a file that has a second link kept: for a leftover whose
 *  removal only drops one link (lib/write-spool.mjs SPOOL_TMP_RE). */
export function ownFilesAnyLinks(tmp, ...res) {
  return listOwn(tmp, res, true);
}

function listOwn(tmp, res, anyLinks) {
  const uid = typeof process.getuid === "function" ? process.getuid() : null;
  let names = [];
  try {
    names = fs.readdirSync(tmp);
  } catch {
    return [];
  }
  return names.flatMap((name) => {
    if (!res.some((re) => re.test(name))) return [];
    const file = path.join(tmp, name);
    try {
      const st = fs.lstatSync(file);
      return st.isFile() && (anyLinks || st.nlink === 1) && (uid === null || st.uid === uid)
        ? [{ name, file, st }]
        : [];
    } catch {
      return [];
    }
  });
}

/** Take `file` for this process by renaming it to a claim of its own, named
 *  by `kind` and `ext`; the claim's path, "" when another process took it first. */
export function claimFile(file, { kind, ext, tmp = os.tmpdir() }) {
  const to = tmpStatePath(kind, `${file}|${process.pid}|${crypto.randomBytes(8).toString("hex")}`, { ext, tmp });
  try {
    fs.renameSync(file, to);
    return to;
  } catch {
    return "";
  }
}

/** Remove `file`; true when it is gone. */
export function removeFile(file) {
  try {
    fs.unlinkSync(file);
    return true;
  } catch (e) {
    return e && e.code === "ENOENT";
  }
}

/** Write `value` as JSON; true when it was written. */
export function writeJsonFile(file, value) {
  try {
    writePrivateFile(file, JSON.stringify(value));
    return true;
  } catch {
    return false;
  }
}

/** An integer cursor kept as text; 0 when missing or malformed. */
export function readCursor(file) {
  try {
    const n = parseInt(readPrivateFile(file).trim(), 10);
    return Number.isInteger(n) && n > 0 ? n : 0;
  } catch {
    return 0;
  }
}

export function writeCursor(file, n) {
  try {
    writePrivateFile(file, String(n));
    return true;
  } catch {
    return false;
  }
}

export const STALE_STATE_MS = 24 * 60 * 60 * 1000;
/** How long state that may still hold a session off the record is kept. */
export const OFF_RECORD_KEEP_MS = 90 * 24 * 60 * 60 * 1000;
// tmpStatePath's names but the MCP project contexts (lib/mcp-project.mjs removes those
// once their client exits) and the code hook's event files (lib/code-events.mjs keeps
// their lines until the server has them, and drops them after seven days), and the
// recalled-key and code-trace stashes named by session id. An offhold file's two
// extensions, and those of the session rule's hold (lib/session-protection.mjs),
// keep them out of this pattern (sweepOffhold).
const STATE_FILE_RE =
  /^loom-(?!mcp-project-|code-events)(?:[a-z0-9-]+-[0-9a-f]{12}(?:\.[a-z]+)?|(?:recalled|code-trace)-[\w-]+\.json)$/;
const OFFHOLD_FILE_RE = /^loom-(?:offhold|protecthold)-[0-9a-f]{12}\.hold\.json$/;
// An offhold's temporary file, left by a process that stopped before its rename.
const OFFHOLD_TMP_RE = /^loom-offhold-[0-9a-f]{12}\.hold\.json\.\d+\.[0-9a-f]{6}\.tmp$/;

/** Remove this user's state files in `tmp` untouched for `maxAgeMs`: a session's
 *  journal and cursors outlive it, since SessionEnd hooks run in parallel and none
 *  of them can know it is the last reader. Returns how many were removed. */
export function sweepStaleStateFiles({ tmp = os.tmpdir(), maxAgeMs = STALE_STATE_MS, now = Date.now() } = {}) {
  let removed = 0;
  let names = [];
  try {
    names = fs.readdirSync(tmp);
  } catch {
    return 0;
  }
  const uid = typeof process.getuid === "function" ? process.getuid() : null;
  for (const name of names) {
    if (OFFHOLD_FILE_RE.test(name)) {
      if (sweepOffhold(path.join(tmp, name), { uid, now })) removed += 1;
      continue;
    }
    if (!STATE_FILE_RE.test(name) && !OFFHOLD_TMP_RE.test(name)) continue;
    const file = path.join(tmp, name);
    try {
      const st = fs.lstatSync(file);
      if (!st.isFile() || (uid !== null && st.uid !== uid) || now - st.mtimeMs < maxAgeMs) continue;
      fs.unlinkSync(file);
      removed += 1;
    } catch {
      /* gone already, or not ours to remove */
    }
  }
  return removed;
}

/** Remove an offhold file (lib/session-lineage.mjs), or a session rule's hold
 *  (lib/session-protection.mjs), once it can hold no live session: after
 *  OFF_RECORD_KEEP_MS, or after STALE_STATE_MS when the transcript it names,
 *  which existed when it was written, is gone. A fresh one is never read, and
 *  one that does not parse waits for the long bound. */
function sweepOffhold(file, { uid, now }) {
  try {
    const st = fs.lstatSync(file);
    if (!st.isFile() || (uid !== null && st.uid !== uid)) return false;
    const age = now - st.mtimeMs;
    if (age < STALE_STATE_MS) return false;
    if (age < OFF_RECORD_KEEP_MS) {
      const transcript = JSON.parse(readPrivateFile(file))?.transcript;
      if (typeof transcript !== "string" || !transcript || fs.existsSync(transcript)) return false;
    }
    fs.unlinkSync(file);
    return true;
  } catch {
    return false; // gone already, unparseable, or not ours to remove
  }
}
