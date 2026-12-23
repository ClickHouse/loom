// A session's append-only state files in $TMPDIR, one JSON object a line, beside
// tmp-state.mjs's JSON files. The processes of one session run side by side: a JSON
// file that each of them rewrites loses entries, while an appended line lands whole
// after the others, and every reader sees one order.
//
// Best effort, like all tmp state: a line that could not be written, or that does not
// parse, is as if its hook had not run. Without a session id nothing is kept or read.

import fs from "node:fs";
import { readPrivateFile, sessionStatePath, writePrivateFile } from "./tmp-state.mjs";
import { parseLines } from "./transcript.mjs";

/** The size at which a log takes no more lines: about 5,000 of them, which a reader
 *  parses in under 2 ms. */
export const SESSION_LOG_MAX = 256 * 1024;

const logPath = (kind, sessionId, tmp) => sessionStatePath(kind, sessionId, { ext: ".jsonl", tmp });
const lineOf = (entry) => `${JSON.stringify(entry)}\n`;

/** Add `entry` as one line; false when it could not, or the log is full. */
export function appendLog(kind, sessionId, entry, { max = SESSION_LOG_MAX, tmp } = {}) {
  if (!sessionId) return false;
  const file = logPath(kind, sessionId, tmp);
  try {
    if ((fs.lstatSync(file, { throwIfNoEntry: false })?.size ?? 0) >= max) return false;
    writePrivateFile(file, lineOf(entry), { append: true });
    return true;
  } catch {
    return false;
  }
}

/** Every line that parses as an object, oldest first. */
export function readLog(kind, sessionId, { tmp } = {}) {
  if (!sessionId) return [];
  try {
    const entries = parseLines(readPrivateFile(logPath(kind, sessionId, tmp)));
    return entries.filter((e) => e && typeof e === "object" && !Array.isArray(e));
  } catch {
    return [];
  }
}

/** Replace the log by one entry; false when it could not. */
export function restartLog(kind, sessionId, entry, { tmp } = {}) {
  if (!sessionId) return false;
  try {
    writePrivateFile(logPath(kind, sessionId, tmp), lineOf(entry));
    return true;
  } catch {
    return false;
  }
}
