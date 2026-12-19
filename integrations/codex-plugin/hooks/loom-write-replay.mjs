#!/usr/bin/env node
// Detached replayer of the write spool: posts the writes the server could not
// take (lib/write-spool.mjs holds the spool and the policy), each with the
// Idempotency-Key of its first send. A hook that found the server up, or a
// session start, starts it (startReplay), never the host, so the host waits on
// none of its requests. It runs in the environment of the hook that started
// it, so it resolves that hook's server and token, and prints nothing.
//
// Usage: node loom-write-replay.mjs <job-file.json>

import { planeEnabled, runHookMain, scheduleExit } from "../lib/loom-client.mjs";
import { removeFile } from "../lib/tmp-state.mjs";
import { replayWrites } from "../lib/write-spool.mjs";

// replayWrites stops posting after this long; a post it started then is
// bounded by what is left of it. A replayer still running past EXIT_MS exits
// at once, without settling: the lines it holds stay in its claim file, which a
// later replay takes over once the claim is CLAIM_STALE_MS old.
const DEADLINE_MS = 60_000;
const EXIT_MS = DEADLINE_MS + 5_000;

async function main() {
  scheduleExit(0, EXIT_MS);
  // The job file only names the start: it holds nothing to read.
  if (process.argv[2]) removeFile(process.argv[2]);
  // A write is sent only while the plane it belongs to runs: observations are
  // memory's, usage counters the ledger's. A line of a plane that is off waits.
  await replayWrites({
    deadlineMs: DEADLINE_MS,
    allowed: (op) => (op === "cost.record_turns" ? planeEnabled("ledger") : planeEnabled("memory")),
  });
}

if (process.env.LOOM_HOOK_NO_MAIN !== "1") runHookMain(main);
