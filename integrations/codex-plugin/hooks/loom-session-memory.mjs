#!/usr/bin/env node
// Loom session memory — hands the session's real turns to
// memory.set_from_messages(defer=true) in windows, each the turns after this
// session's cursor:
//
//   PreCompact  → the turns the compaction is about to fold away
//   Stop        → the turns since the last window, once there are enough of
//                 them or the last window is old enough (`stopHandsOff`)
//   SessionEnd  → the rest
//
// The server extracts the facts, writes the session summary, judges the
// outcome, distils reflections and keeps the turns as the facts' source
// evidence; the hook itself runs no model (see lib/session-memory.mjs). A
// session that is never ended, or whose host is killed, has had its turns
// extracted up to its last window.
//
// The cursor moves before the post goes to the detached flusher, which puts it
// back when the post fails; a hook that reads the cursor after another moved
// it sends nothing for those turns. No lock is taken: a flusher killed between
// a failed post and its restore loses that window, and two hooks of one
// session that overlap between the read and the move send one window twice,
// which the write path's duplicate handling absorbs.
//
// The hand-off at SessionEnd also says what the session changed in its
// checkout, which is not known before it ends, and carries what the session's
// test runs cost, whether or not its turns are sent: one memory.set of the
// repository's test cost row, where the session's runs of a test file say
// something the row its prompts read last does not, in that row's checkout
// (lib/test-cost.mjs; LOOM_TEST_REPORT=off stops it).
// The session's cost state is removed there, whatever is handed off. So it is
// with the repository's command conventions row: one memory.set of the counts
// of the flags the session added to commands it had already run
// (lib/command-flags.mjs), and with its command cost row: one memory.set of
// what the session's slow shell calls took (lib/command-cost.mjs), both
// under the same switches.
//
// A window keeps only what may leave (lib/session-switches.mjs): no turn of
// an off-the-record span and no switch line. A session that is off hands
// nothing off, and one that ever went off sends no repository rows and no
// change record, which read the whole session.
//
// With capture review on (lib/capture-review.mjs) a window carries `proposed`,
// so in a namespace that is the token's own its memories wait for the
// developer's OK, and `expire_offered_before` once some were offered to them.
// The switch and the cached ownership are read at each window, so turning
// review on, or a token that acts as the developer, holds the next window.
//
// Off-switch: LOOM_SESSION_MEMORY=off. LOOM_SESSION_MEMORY_EVERY_TURNS (40)
// and LOOM_SESSION_MEMORY_IDLE_MINUTES (30) set when a Stop hands off; 0 turns
// that rule off. Needs a writer token; fire-and-forget through the detached
// flusher so the agent never waits on the request.

import fs from "node:fs";

import {
  envNumber,
  envSwitch,
  planeEnabled,
  readStdinJson,
  resolveScope,
  resolveServerUrl,
  resolveToken,
  runHookMain,
  scheduleExit,
  tokenId,
} from "../lib/loom-client.mjs";
import { captureFields, entryKey, readEntry } from "../lib/capture-review.mjs";
import { commandsPost, endCommands } from "../lib/command-cost.mjs";
import { endFlags, flagsPost } from "../lib/command-flags.mjs";
import { dispatchFlush } from "../lib/flush-job.mjs";
import {
  changeCommit,
  changedFiles,
  readsAsTranscript,
  sessionMemoryBody,
  sessionToolEchoes,
  stopHandsOff,
  transcriptTurns,
} from "../lib/session-memory.mjs";
import { costPost, endCost } from "../lib/test-cost.mjs";
import { sessionStart } from "../lib/test-gate.mjs";
import { testReportOn } from "../lib/test-report.mjs";
import { editedFiles } from "../lib/working-memory.mjs";
import { readRecalledStash, recalledStashPath } from "../lib/run-hook.mjs";
import { captureDeclaration } from "../lib/user-corrections.mjs";
import { keptObjs, keptTurns, noteLineSpans, offView, personTurns } from "../lib/session-switches.mjs";
import { completeLines, fileSize, parseLines, readRange, readTail } from "../lib/transcript.mjs";
import { readCursor, readJsonFile, removeFile, sessionStatePath, writeCursor } from "../lib/tmp-state.mjs";
import { journalTurns, readJournal, rowsSince } from "../lib/turn-journal.mjs";

const EVENTS = ["PreCompact", "Stop", "SessionEnd"];
const MAX_TRANSCRIPT_BYTES = 8 * 1024 * 1024; // read the tail of a huge transcript only
const EVERY_TURNS = envNumber("LOOM_SESSION_MEMORY_EVERY_TURNS", 40, { min: 0 });
const IDLE_MINUTES = envNumber("LOOM_SESSION_MEMORY_IDLE_MINUTES", 30, { min: 0 });

/** When `file` was last written (epoch ms); null when there is none. */
function writtenAt(file) {
  try {
    return fs.statSync(file).mtimeMs;
  } catch {
    return null;
  }
}

/** The session after the cursor `from`: `turns`, the real turns that follow
 *  it; `next`, where the cursor goes once they are sent; and `session()`,
 *  read only for a window that is sent: `before`, the turns ahead of the
 *  cursor, and `objs`, the transcript rows the session's tool calls and edits
 *  are read from. A transcript's cursor is a byte offset, and only the last
 *  MAX_TRANSCRIPT_BYTES of the file are read. A client whose transcript holds
 *  no row this script reads (it names none, or one in a shape of its own) is
 *  read from the turn journal, whose cursor is a row index. */
function windowSince(transcript, sessionId, from, view) {
  const size = transcript ? fileSize(transcript) : 0;
  const floor = Math.max(0, size - MAX_TRANSCRIPT_BYTES);
  const start = from <= size ? from : 0;
  // A read from the floor begins inside a line; one from the cursor does not.
  const rows = (lo, hi, partialHead) => completeLines(readRange(transcript, lo, hi - lo), lo, { partialHead });
  const parsed = (lines) => parseLines(lines.map((l) => l.text).join("\n"));
  const fresh = size ? rows(Math.max(start, floor), size, floor > start) : [];
  const objs = parsed(fresh);
  if (readsAsTranscript(objs)) {
    return {
      turns: transcriptTurns(keptObjs(objs, view)),
      // The prompts a switch line is looked for in: the person's rows, read
      // from their text blocks as `keptObjs` reads them.
      all: personTurns(objs),
      next: fresh[fresh.length - 1].end,
      session: () => {
        const prior = start > floor ? keptObjs(parsed(rows(floor, start, floor > 0)), view) : [];
        return { before: transcriptTurns(prior), objs: [...prior, ...keptObjs(objs, view)] };
      },
    };
  }
  const journal = readJournal(sessionId);
  const after = journalTurns(rowsSince(journal, from), sessionId);
  return {
    turns: keptTurns(after, view),
    all: after,
    next: after.length ? journal.at(-1).i + 1 : from,
    session: () => ({
      before: keptTurns(
        journalTurns(
          journal.filter((r) => r.i < from),
          sessionId,
        ),
        view,
      ),
      objs: size ? keptObjs(parseLines(readTail(transcript, MAX_TRANSCRIPT_BYTES)), view) : [],
    }),
  };
}

/** Move the cursor past a window, then hand its post to the flusher, which
 *  puts the cursor back when the post fails; so does this when no flusher
 *  could be started. */
function dispatch(post, cursorFile, advanceTo, rollbackTo) {
  writeCursor(cursorFile, advanceTo);
  if (!dispatchFlush({ posts: [post], cursorPath: cursorFile, advanceTo, rollbackTo })) {
    writeCursor(cursorFile, rollbackTo);
  }
}

async function main() {
  const event = process.argv[2] || "";
  if (!EVENTS.includes(event)) return scheduleExit(0);
  const payload = await readStdinJson();
  const sid = payload.session_id || "";
  const ends = event === "SessionEnd";
  const view = offView(payload);
  // This hook removes the capture hook's recalled stash, once its last window
  // read the keys the session was served, and its own cursor when the session
  // ends. The turn journal stays: the other SessionEnd hooks run alongside this
  // one and read it too; SessionStart sweeps stale journals.
  const cursorFile = sessionStatePath("memory", sid, { ext: ".offset" });
  const from = readCursor(cursorFile);
  const handedOffAt = writtenAt(cursorFile);
  if (ends) removeFile(cursorFile);
  const stores = !view.off && planeEnabled("memory") && envSwitch("LOOM_SESSION_MEMORY", true) && resolveToken();
  // Read for a session that stores, and removed for every session.
  const repoRows = ends && stores && testReportOn() && !view.everOff;
  const cost = repoRows ? costPost(sid, payload.cwd) : null;
  const flags = repoRows ? flagsPost(sid) : null;
  const commands = repoRows ? commandsPost(sid) : null;
  if (ends) endCost(sid);
  if (ends) endFlags(sid);
  if (ends) endCommands(sid);
  const window = stores ? await handOff(event, payload, from, handedOffAt, view) : null;
  if (ends) removeFile(recalledStashPath(sid));
  if (stores) {
    if (ends) {
      const posts = [window && window.post, cost, flags, commands].filter(Boolean);
      // Spawn failure: nothing is lost that the next session cannot say again.
      if (posts.length) dispatchFlush({ posts });
    } else if (window) {
      dispatch(window.post, cursorFile, window.next, from);
    }
  }
  scheduleExit(0);
}

/** The flusher's post of the turns after the cursor and where the cursor goes
 *  once they are sent, `{ post, next }`; or none, and the cursor stays, so the
 *  turns join the next window: no turn follows the cursor, a Stop's window is
 *  not due, or the window has too little to extract. */
async function handOff(event, payload, from, handedOffAt, view) {
  // With both rules off no Stop hands off: the transcript is not read for it.
  if (event === "Stop" && !EVERY_TURNS && !IDLE_MINUTES) return;
  const transcript = payload.transcript_path || "";
  const window = windowSince(transcript, payload.session_id, from, view);
  // A switch line the prompt hook did not see holds for later windows too.
  noteLineSpans(payload.session_id, window.all, view);
  if (!window.turns.length) return;
  if (event === "Stop") {
    // The last hand-off is the cursor's last write, or the session's first
    // turn for a session that has no cursor yet.
    const since = handedOffAt ?? Date.parse(window.turns[0].timestamp);
    if (!stopHandsOff(window.turns, { everyTurns: EVERY_TURNS, idleMinutes: IDLE_MINUTES, since })) return;
  }
  const { before, objs } = window.session();
  const echoes = sessionToolEchoes(objs);
  const scope = resolveScope(payload.cwd);
  // Whether the server counts the user's corrections in this window, and the
  // keys the session was served, which those corrections may name.
  const declaration = captureDeclaration({ scopeKey: `${resolveServerUrl()}|${scope.org}|${scope.namespace}` });
  const opts = {
    echoes,
    before,
    review: reviewFields(scope, payload.session_id),
    declaration,
    servedKeys: readRecalledStash(payload.session_id),
  };
  const body = sessionMemoryBody(scope, payload, window.turns, opts);
  if (!body) return;
  if (event === "SessionEnd" && !view.everOff) await addChange(body, payload, transcript, objs);
  return { post: { op: "memory.set_from_messages", body }, next: window.next };
}

/** Capture review's fields for this window: the switch, and this token's
 *  cached ownership of the namespace, read now; the session's start from the
 *  state its SessionStart wrote (0 without one). */
function reviewFields(scope, sessionId) {
  const startedAt = Number(readJsonFile(sessionStatePath("capreview", sessionId)).started_at) || 0;
  const entry = readEntry(entryKey(resolveServerUrl(), scope.org, scope.namespace));
  return captureFields(entry, { sessionId, startedAt, digest: tokenId(resolveToken()) });
}

/** What the session changed in its checkout, for its fix record: asked of git
 *  only for a session that is sent, and left out when it is not known. A
 *  transcript read from its tail shows neither when the session began nor
 *  every edit-tool call, so its session's change is not known. */
async function addChange(body, payload, transcript, objs) {
  const whole = fileSize(transcript) <= MAX_TRANSCRIPT_BYTES;
  const began = sessionStart(objs);
  const edited = editedFiles(objs);
  const changed = whole ? changedFiles(payload.cwd || process.cwd(), began, edited) : null;
  if (changed) body.changed_files = changed;
  // The commit that holds those changes, when HEAD's history has one of the
  // session's own that touches every file its edit tool wrote.
  const commit = changed && changed.length ? await changeCommit(payload.cwd || process.cwd(), began, edited) : "";
  if (commit) body.extra_tags.push(`change:${commit}`);
}

runHookMain(main);
