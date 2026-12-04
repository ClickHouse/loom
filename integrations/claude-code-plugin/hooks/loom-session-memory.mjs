#!/usr/bin/env node
// Loom session memory — SessionEnd hands the session's real turns to
// memory.set_from_messages(defer=true), once. The server extracts the facts,
// writes the session summary, judges the outcome, distils reflections and keeps
// the turns as the facts' source evidence; the hook itself runs no model (see
// lib/session-memory.mjs).
//
// The same hand-off carries what the session's test runs cost, whether or
// not its turns are sent: one memory.set of the repository's test cost row,
// where the session's runs of a test file say something the row one of its
// prompts read does not (lib/test-cost.mjs; LOOM_TEST_REPORT=off stops it).
// The session's cost state is removed here, whatever is handed off.
//
// Off-switch: LOOM_SESSION_MEMORY=off. Needs a writer token; fire-and-forget
// through the detached flusher so the agent never waits on the request.

import {
  envSwitch,
  planeEnabled,
  readStdinJson,
  resolveScope,
  resolveToken,
  runHookMain,
  scheduleExit,
} from "../lib/loom-client.mjs";
import { dispatchFlush } from "../lib/flush-job.mjs";
import {
  changeCommit,
  changedFiles,
  sessionMemoryBody,
  sessionToolEchoes,
  transcriptTurns,
} from "../lib/session-memory.mjs";
import { costPost, endCost } from "../lib/test-cost.mjs";
import { sessionStart } from "../lib/test-gate.mjs";
import { testReportOn } from "../lib/test-report.mjs";
import { editedFiles } from "../lib/working-memory.mjs";
import { readRecalledStash, recalledStashPath } from "../lib/run-hook.mjs";
import { fileSize, parseLines, readTail } from "../lib/transcript.mjs";
import { removeFile } from "../lib/tmp-state.mjs";
import { journalTurns, readJournal } from "../lib/turn-journal.mjs";

const MAX_TRANSCRIPT_BYTES = 8 * 1024 * 1024; // read the tail of a huge transcript only

async function main() {
  const event = process.argv[2] || "";
  if (event !== "SessionEnd") return scheduleExit(0);
  const payload = await readStdinJson();
  const sid = payload.session_id || "";
  // Only this hook reads the capture hook's recalled stash, so it removes it. The turn
  // journal stays: the other SessionEnd hooks run alongside this one and read it too;
  // SessionStart sweeps stale journals.
  const recalledKeys = readRecalledStash(sid);
  const journal = readJournal(sid);
  removeFile(recalledStashPath(sid));
  const stores = planeEnabled("memory") && envSwitch("LOOM_SESSION_MEMORY", true) && resolveToken();
  // Read for a session that stores, and removed for every session.
  const cost = stores && testReportOn() ? costPost(sid, payload.cwd, () => resolveScope(payload.cwd)) : null;
  endCost(sid);
  if (stores) {
    const posts = [await handOff(payload, journal, recalledKeys), cost].filter(Boolean);
    // Spawn failure: nothing is lost that the next session cannot say again.
    if (posts.length) dispatchFlush({ posts });
  }
  scheduleExit(0);
}

/** The flusher's post of the session's turns, or none for a session with
 *  nothing to extract. */
async function handOff(payload, journal, recalledKeys) {
  const transcript = payload.transcript_path || "";
  // The transcript's turns when the client names one this script can read;
  // the turn journal's otherwise.
  const objs = transcript ? parseLines(readTail(transcript, MAX_TRANSCRIPT_BYTES)) : [];
  let turns = objs.length ? transcriptTurns(objs) : [];
  const echoes = sessionToolEchoes(objs);
  if (!turns.length) turns = journalTurns(journal);
  if (!turns.length) return;
  // Hand the extractor the keys this session recalled (the capture hook's stash).
  const body = sessionMemoryBody(resolveScope(payload.cwd), payload, turns, { recalledKeys, echoes });
  if (!body) return;
  // What the session changed in its checkout, for its fix record: asked of git
  // only for a session that is sent, and left out when it is not known. A
  // transcript read from its tail shows neither when the session began nor
  // every edit-tool call, so its session's change is not known.
  const whole = fileSize(transcript) <= MAX_TRANSCRIPT_BYTES;
  const began = sessionStart(objs);
  const edited = editedFiles(objs);
  const changed = whole ? changedFiles(payload.cwd || process.cwd(), began, edited) : null;
  if (changed) body.changed_files = changed;
  // The commit that holds those changes, when HEAD's history has one of the
  // session's own that touches every file its edit tool wrote.
  const commit = changed && changed.length ? await changeCommit(payload.cwd || process.cwd(), began, edited) : "";
  if (commit) body.extra_tags.push(`change:${commit}`);
  return { op: "memory.set_from_messages", body };
}

runHookMain(main);
