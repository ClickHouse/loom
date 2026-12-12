// Which store a session saved to: Loom (the agent's Loom write tools), the
// client's native memory (the agent's file edits in its folder), and what the
// client wrote there itself (native files new or changed since the session
// started that no edit of the agent explains). The counts ride run.complete's
// metadata as `store_writes`; a session that ever went off the record sends
// none. Counting is local and sends nothing:
//
//   $TMPDIR/loom-native-snap-<12 hex>.json   the native files at the session's first start
//   $TMPDIR/loom-store-writes-<12 hex>.log   `v1`, then one line per counted call:
//                                            `l` a Loom save, `r` any other Loom tool,
//                                            `n <rel>` a native file the agent edited
//
// A resumed session keeps both and counts on. The stale-state sweep removes
// them a day after their last write.

import fs from "node:fs";
import os from "node:os";
import path from "node:path";

import { isErrorEvent } from "./after-tool.mjs";
import { hookClient } from "./hook-client.mjs";
import { checkoutDir, extractFiles, inferActionType, pathUnder } from "./loom-client.mjs";
import { SCAN_CAP, nativeFiles, nativeState } from "./native-memory.mjs";
import { sessionView } from "./session-lineage.mjs";
import { readJsonFile, readPrivateFile, sessionStatePath, writeJsonFile, writePrivateFile } from "./tmp-state.mjs";

const CLIENTS = new Set(["claude-code", "codex"]);
const LOG_HEADER = "v1";
// A longer log is not read: its counts are no data.
const LOG_MAX = 1024 * 1024;
// The server's bound on one count.
const COUNT_MAX = 10000;
// The Loom tools that save; `loom_op` saves when the op it names is one of them.
const SAVE_TOOL_RE = /(?:^|__)loom_(?:memory_(?:set|update|update_by_id|pin|bulk_set)|decision_record)$/;
const OP_TOOL_RE = /(?:^|__)loom_op$/;
const LOOM_TOOL_RE = /(?:^|__)loom_/;

const snapPath = (sessionId, tmp) => sessionStatePath("native-snap", sessionId, { tmp });
const logPath = (sessionId, tmp) => sessionStatePath("store-writes", sessionId, { ext: ".log", tmp });

/** The native files of `state`'s folder: {rel: [mtimeMs, size]}, and whether
 *  the folder holds more than the scan reads. */
function listing(state) {
  const files = nativeFiles(state, { limit: SCAN_CAP + 1 });
  return {
    files: Object.fromEntries(files.slice(0, SCAN_CAP).map((f) => [f.rel, [f.mtimeMs, f.size]])),
    truncated: files.length > SCAN_CAP,
  };
}

/** At a session's start: the native folder's files and the log's header,
 *  each written only when the session has none yet. */
export function startStoreWrites(payload, { client = hookClient(), env = process.env, tmp = os.tmpdir() } = {}) {
  const sessionId = String(payload?.session_id || "");
  if (!sessionId || !CLIENTS.has(client)) return;
  const snap = snapPath(sessionId, tmp);
  if (!fs.existsSync(snap)) {
    const state = nativeState(client, { start: checkoutDir(payload), env });
    const dir = state.known ? state.dir : "";
    writeJsonFile(snap, { v: 1, client, dir, ...(dir ? listing(state) : { files: {}, truncated: false }) });
  }
  const log = logPath(sessionId, tmp);
  if (!fs.existsSync(log)) {
    try {
      writePrivateFile(log, `${LOG_HEADER}\n`, { append: true });
    } catch {
      /* no header: the session's counts read as no data */
    }
  }
}

/** The log lines a successful tool call in `payload` adds: `l` or `r` for a
 *  Loom tool, `n <rel>` for each native file an edit names, but MEMORY.md. */
function storeLines(payload, tmp) {
  const name = String(payload.tool_name || "");
  // An op is its tool's name with dots for underscores: `memory.set`, `loom_memory_set`.
  const op = `loom_${String(payload.tool_input?.op || "").replace(/\./g, "_")}`;
  if (SAVE_TOOL_RE.test(name) || (OP_TOOL_RE.test(name) && SAVE_TOOL_RE.test(op))) return ["l"];
  if (LOOM_TOOL_RE.test(name)) return ["r"];
  if (inferActionType(name, false) !== "file_edit") return [];
  const { dir } = readJsonFile(snapPath(payload.session_id, tmp));
  if (typeof dir !== "string" || !dir) return [];
  // A patch names its files relative to the session's directory.
  const cwd = checkoutDir(payload);
  return extractFiles(payload.tool_input)
    .map((p) => pathUnder(dir, path.resolve(cwd, p)))
    .filter((rel) => rel && rel !== "MEMORY.md")
    .map((rel) => `n ${encodeURIComponent(rel)}`);
}

/** After a tool call: one append to the session's log when the call saved
 *  something or used a Loom tool. A failed call counts nothing, and neither
 *  does a session whose start wrote no log: its counts are no data. */
export function noteStoreWrite(payload, { tmp = os.tmpdir() } = {}) {
  if (!payload?.session_id || isErrorEvent("PostToolUse", payload)) return;
  const log = logPath(payload.session_id, tmp);
  if (!fs.existsSync(log)) return;
  const lines = storeLines(payload, tmp);
  if (!lines.length) return;
  try {
    writePrivateFile(log, `${lines.join("\n")}\n`, { append: true });
  } catch {
    /* uncounted: the counts come out low */
  }
}

/** The log's lines after its header; null when it is missing, too long or
 *  was not started at the session's start. */
function logLines(sessionId, tmp) {
  let text;
  try {
    text = readPrivateFile(logPath(sessionId, tmp));
  } catch {
    return null;
  }
  const lines = text.split("\n").filter(Boolean);
  return text.length <= LOG_MAX && lines[0] === LOG_HEADER ? lines.slice(1) : null;
}

/** Native files new or changed since the snapshot that no edit in `edited`
 *  (encoded as the log writes them) explains; null when either listing is
 *  missing or cut short. */
function harnessWrites(snap, edited) {
  if (snap?.v !== 1 || !snap.dir || snap.truncated || !snap.files || typeof snap.files !== "object") return null;
  const now = listing({ client: snap.client, dir: snap.dir });
  if (now.truncated) return null;
  return Object.entries(now.files).filter(([rel, [mtimeMs, size]]) => {
    const before = snap.files[rel];
    const same = Array.isArray(before) && before[0] === mtimeMs && before[1] === size;
    return !same && !edited.has(encodeURIComponent(rel));
  }).length;
}

/**
 * At the session's end: `{client, loom, native, harness}` for run.complete's
 * `store_writes`, each count an integer or null when it cannot be known; null
 * for a session that ever went off the record (`view`, else read here) and for
 * a client other than Claude Code or Codex. Codex's `loom` is known only once
 * its hooks saw a Loom tool.
 */
export function storeWritesAtEnd(
  payload,
  { client = hookClient(), env = process.env, tmp = os.tmpdir(), view = null } = {},
) {
  const sessionId = String(payload?.session_id || "");
  if (!sessionId || !CLIENTS.has(client)) return null;
  if ((view ?? sessionView(sessionId, { env, tmp })).everOff) return null;
  const lines = logLines(sessionId, tmp);
  if (!lines) return { client, loom: null, native: null, harness: null };
  const snap = readJsonFile(snapPath(sessionId, tmp), null);
  const saves = lines.filter((l) => l === "l").length;
  const edits = lines.filter((l) => l.startsWith("n ")).map((l) => l.slice(2));
  const sawLoom = client === "claude-code" || lines.some((l) => l === "l" || l === "r");
  return {
    client,
    loom: sawLoom ? Math.min(COUNT_MAX, saves) : null,
    native: snap?.dir ? Math.min(COUNT_MAX, edits.length) : null,
    harness: harnessWrites(snap, new Set(edits)),
  };
}
