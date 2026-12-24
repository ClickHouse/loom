// The files a session read or edited, for the recall mode `topic`: a prompt that names one
// of them names no new file (lib/topic-shift.mjs). The log holds hashes of a file's name,
// never a path, and is never sent. It has every file of the session's finished tool calls, a
// subagent's too, whatever loom-file-context looks up, and a compaction does not clear it.
//
// A line is {k: pathKeys(file)}, one for each file: room for about 8,000.

import path from "node:path";

import { readPaths, targetPaths } from "./file-context.mjs";
import { appendLog, readLog } from "./session-log.mjs";
import { pathKeys } from "./topic-shift.mjs";

const KIND = "session-paths";

/** The path keys of every file the session read or edited. */
export function sessionPathKeys(sessionId) {
  return readLog(KIND, sessionId).flatMap(({ k }) => (Array.isArray(k) ? k : []));
}

/** The files the tool call of `payload` reads or edits. Absolute: a patch names a file of
 *  the checkout's root by its name alone. */
export const callFiles = ({ tool_name: tool, tool_input: input, cwd = process.cwd() }) => [
  ...readPaths(tool, input, cwd),
  ...targetPaths(tool, input).map((file) => path.resolve(cwd, file)),
];

/** Note the files the finished tool call of `payload` read or edited, each once a session. */
export function notePaths(payload) {
  const { session_id: sessionId } = payload;
  const files = callFiles(payload);
  if (!files.length) return;
  const known = new Set(sessionPathKeys(sessionId));
  for (const keys of files.map(pathKeys)) {
    if (!keys.length || known.has(keys.at(-1))) continue;
    appendLog(KIND, sessionId, { k: keys });
    for (const key of keys) known.add(key);
  }
}
