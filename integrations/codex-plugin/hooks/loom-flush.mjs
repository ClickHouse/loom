#!/usr/bin/env node
// Detached flusher: delivers one job a hook handed off (lib/flush-job.mjs
// holds the job shapes and the delivery policy) and removes the job file.
// It outlives the hook that spawned it, so the host never waits on it; its
// requests are bounded by the LOOM_HOOK_TIMEOUT_MS the spawner set, and a
// hard exit backs that bound.
//
// Every job is a memory-plane hook's (the conversation, a brief, the session
// hand-off), so an install whose mode leaves memory out delivers none: a job
// file left by a session of another mode is removed unsent.
//
// Usage: node loom-flush.mjs <job-file.json>

import { runFlushJob } from "../lib/flush-job.mjs";
import {
  planeEnabled,
  postBounded,
  requestTimeoutMs,
  resolveServerUrl,
  resolveToken,
  runHookMain,
  scheduleExit,
} from "../lib/loom-client.mjs";
import { recordingFromAppends, writeRecording } from "../lib/recording.mjs";
import { useHooksServer } from "../lib/plugin-options.mjs";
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
  // Every request is bounded by requestTimeoutMs. The posts run in parallel and
  // the appends one at a time, none started after the first bound, so the last
  // one ends by the second: two bounds, plus slack. Appends left unsent keep
  // the cursor where it was, and the next Stop sends them.
  const bound = requestTimeoutMs();
  scheduleExit(0, 2 * bound + 5000);
  const appendsStartBy = Date.now() + bound;
  let job = null;
  try {
    job = JSON.parse(readPrivateFile(jobPath));
  } catch {
    /* unreadable or garbage: nothing to deliver */
  }
  const token = resolveToken();
  if (planeEnabled("memory") && job && typeof job === "object") {
    const serverUrl = resolveServerUrl();
    await runFlushJob(job, {
      // Without a token every post fails, so an optimistic cursor rolls back.
      post: (op, body) => (token ? postBounded(op, body, { token, serverUrl }) : Promise.resolve(null)),
      cursor,
      appendsStartBy,
      // Keep what the server said about the Record conversations switch, so
      // the next Stop does not send turns it will not keep.
      noteRecording: (appends, replies) => {
        const first = appends[0] || {};
        writeRecording(serverUrl, first.org, first.namespace, recordingFromAppends(replies));
      },
    });
  }
  removeFile(jobPath);
}

runHookMain(main);
