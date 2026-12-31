#!/usr/bin/env node
// Detached flusher: delivers one job a hook handed off (lib/flush-job.mjs
// holds the job shapes and the delivery policy), settles the job's cursor by
// each post's outcome, releases the job's cursor lease and removes the job
// file. For a save it then learns what the save kept and writes that to the
// session's notices file (runReport). A post the server held for an
// unreadable record is kept to go again (lib/held-writes.mjs), as is one its
// session holds an earlier write of, and after any job the writes held so that
// are due go again as they were held, never rebuilt from the transcript
// (resendHeld). It outlives the hook that spawned it, so the host never waits
// on it; its requests are bounded by the LOOM_HOOK_TIMEOUT_MS the spawner set,
// and a hard exit backs that bound.
//
// Every job is a memory-plane hook's (the conversation, a brief, the session
// hand-off), so an install whose mode leaves memory out delivers none: a job
// file left by a session of another mode is removed unsent.
//
// Usage: node loom-flush.mjs <job-file.json>

import { resendHeld, runFlushJob, runReport } from "../lib/flush-job.mjs";
import { heldAhead, holdWrite } from "../lib/held-writes.mjs";
import {
  planeEnabled,
  postBoundedResult,
  requestTimeoutMs,
  resolveServerUrl,
  resolveToken,
  runHookMain,
  scheduleExit,
} from "../lib/loom-client.mjs";
import { recordingFromAppends, writeRecording } from "../lib/recording.mjs";
import { useHooksServer } from "../lib/plugin-options.mjs";
import { SAVE_POLL_MS, reportExitMs } from "../lib/save-report.mjs";
import { readPrivateFile, removeFile, writeCursor } from "../lib/tmp-state.mjs";

// The cursor and the job file sit in a shared tmp dir: read and write them
// through the private-file helpers, which refuse a planted symlink or file.
const cursor = {
  read(path) {
    try {
      return readPrivateFile(path);
    } catch {
      return "";
    }
  },
  write: writeCursor,
};

async function main() {
  const jobPath = process.argv[2];
  if (!jobPath) return;
  // A replay from the agent's shell goes to the hooks' server.
  useHooksServer();
  const start = Date.now();
  let job = null;
  try {
    job = JSON.parse(readPrivateFile(jobPath));
  } catch {
    /* unreadable or garbage: nothing to deliver */
  }
  // Every request is bounded by requestTimeoutMs. The posts run in parallel,
  // then the appends one at a time, in transcript order, so a Stop's fifty
  // can take many bounds. None starts after four bounds and the last ends by
  // the fifth: five bounds, plus slack. No host waits on this process, and
  // the first failed append ends the batch, so a dead server still costs one
  // bound. Appends left unsent keep the cursor where it was for a later Stop,
  // and a session's last batch has none. A job with no cursor (a session's
  // last window) sends a post the server refused for now again after the
  // wait it names, while that wait ends within a bound of the start, so its
  // posts end by the second bound. A save's job has one post, answered
  // within a bound, and then polls for SAVE_POLL_MS from that answer, so the
  // exit waits for those and the last poll's request. A held write's resend
  // can post up to four times (sendCited's fallbacks), and each of its posts
  // starts only while a bound and a second remain before the exit; one that
  // cannot is not sent and the write is kept (resendHeld's `startBy`), so the
  // exit cuts no post whose answer would settle its file.
  const bound = requestTimeoutMs();
  const appendsStartBy = start + 4 * bound;
  const exitMs = job?.report ? reportExitMs(bound) : 5 * bound + 5000;
  scheduleExit(0, exitMs);
  const resendsStartBy = start + exitMs - bound - 1000;
  const token = resolveToken();
  const serverUrl = resolveServerUrl();
  // Without a token every post answers NO_TOKEN, so an optimistic cursor rolls back.
  const post = (op, body, headers, timeoutMs) => postBoundedResult(op, body, { token, serverUrl, headers, timeoutMs });
  let results = null;
  const memory = planeEnabled("memory");
  if (memory && job && typeof job === "object") {
    ({ results } = await runFlushJob(job, {
      post,
      cursor,
      appendsStartBy,
      hold: (op, body, kept) => holdWrite(op, body, { ...kept, serverUrl, token }),
      waiting: (op, session) => heldAhead(op, session, { serverUrl, token }),
      resendBy: start + bound,
      // Keep what the server said about the Record conversations switch, so
      // the next Stop does not send turns it will not keep.
      noteRecording: (appends, replies) => {
        const first = appends[0] || {};
        writeRecording(serverUrl, first.org, first.namespace, recordingFromAppends(replies));
      },
    }));
  }
  // Removed before a save's report polls: the file holds the session's turns,
  // and the client status check counts a job file ten minutes old as stranded.
  removeFile(jobPath);
  // The polling counts from the post's answer, which the exit allows by a bound after start.
  // The held writes go beside it.
  await Promise.all([
    results && job.report
      ? runReport(job, results[0], { post, deadline: Math.min(Date.now(), start + bound) + SAVE_POLL_MS })
      : null,
    memory ? resendHeld(post, { serverUrl, token, startBy: resendsStartBy }).catch(() => null) : null,
  ]);
}

runHookMain(main);
