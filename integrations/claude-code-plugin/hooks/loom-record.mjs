#!/usr/bin/env node
// One process per event: the host starts this launcher, and it runs the
// event's scripts. A script that only sends data (a tool observation, the
// conversation, usage, the working-memory note, the run's open and close,
// the namespace audit, the session's hand-offs) prints nothing the host
// reads, so one process runs an event's recording scripts, and the host
// waits for it only where nothing may be left to finish the work afterwards.
// The scripts whose answer the host does wait for (a prompt's two lookups,
// the context and the tests line after a tool call, the gates at Stop) run
// in the hook itself, side by side, and what they answer goes to the host as
// one answer. Of those it starts only the ones wired for the call's tool
// whose plane the install's mode runs: where none is, the hook loads no
// script.
//
//   node loom-record.mjs <Event> [client]
//       what the host runs, with the payload on stdin.
//       At a prompt, after a tool call and at Stop the payload goes to a
//       private job file, one detached copy of this script is started on
//       it, and the hook exits; at a prompt it first keeps the run's begin
//       for the copy to ask. The scripts the host waits for run meanwhile,
//       and the hook prints what they answered.
//       With no credential there is nothing to record, and nothing is
//       started.
//       At SessionEnd and before a compaction the event's scripts run here
//       and the hook exits when they have returned. At SessionEnd a host
//       that is torn down when the client exits (a container whose
//       entrypoint is the client, a CI runner that kills what a job leaves
//       behind) would end a detached copy before it had sent anything; a
//       compaction's primer reads the working-memory note they write.
//   node loom-record.mjs <Event> <client or -> <job file>
//       the detached copy, and the replay of a job file a dead copy left:
//       runs the event's recording scripts in this one process, each as if
//       the host had started it, then removes the job file.
//
// A hand-off outlives the hook and the host process: the job file is on disk
// before the hook returns, and the copy runs in its own session with no
// inherited stdio (lib/flush-job.mjs), so neither's exit ends it. It does
// not outlive the machine: a host torn down at the client's exit loses what
// a copy had not sent by then. A copy that cannot be started records
// nothing for that event, and one that dies leaves its job file to be
// replayed; no cursor has moved, so the next Stop sends the conversation
// turns again.
//
// Each script checks the install's mode itself (`planeEnabled`); the launcher
// reads the planes of the scripts the host waits for (WAITED) only to leave
// one unloaded. What the launcher does itself, keeping the run's begin, is
// the ledger's.

import { spawnDetached } from "../lib/flush-job.mjs";
import {
  agentMode,
  normalizePayload,
  planeEnabled,
  printHookAnswer,
  readStdinText,
  resolveScope,
  resolveToken,
  runHooksTogether,
} from "../lib/loom-client.mjs";
import { keepRunBegin, runLedgerEnabled } from "../lib/run-hook.mjs";
import { readPrivateFile, removeFile } from "../lib/tmp-state.mjs";

/** The scripts each event records with, in the order they start. At
 *  SessionEnd loom-run reads the recalled-key stash before
 *  loom-session-memory removes it. */
export const RECORDERS = {
  UserPromptSubmit: ["loom-run", "loom-namespace-health"],
  PostToolUse: ["loom-capture"],
  PostToolUseFailure: ["loom-capture"],
  PreCompact: ["loom-capture", "loom-working-memory", "loom-session-brief", "loom-file-context"],
  Stop: ["loom-capture", "loom-conversation", "loom-usage", "loom-working-memory"],
  SessionEnd: ["loom-capture", "loom-conversation", "loom-run", "loom-session-memory", "loom-session-brief"],
};

/** The events whose recording scripts run in the hook, which exits when they
 *  have returned. */
const RECORDED_IN_HOOK = new Set(["PreCompact", "SessionEnd"]);

/** The scripts whose answer the host waits for, in the order their answers
 *  are joined: they run in the hook. `tools` is the matcher a script has as a
 *  hook of its own, read as Claude Code reads one (names take the whole tool
 *  name, an expression any part of it); `planes` are the planes the script
 *  needs, every one of them. */
export const WAITED = {
  UserPromptSubmit: [
    { script: "loom-prompt-pack", planes: ["code"] },
    { script: "loom-prompt-recall", planes: ["memory"] },
  ],
  PostToolUse: [
    { script: "loom-file-context", tools: "Read|Grep|Bash", planes: ["memory"] },
    { script: "loom-mentor-hint", tools: "mcp__plugin_loom_loom__.*", planes: ["memory", "code"] },
    { script: "loom-blast-radius", tools: "Edit|Write|MultiEdit", planes: ["code"] },
    { script: "loom-test-gate", tools: "Bash|PowerShell", planes: ["code"] },
  ],
  Stop: [
    { script: "loom-test-gate", planes: ["code"] },
    { script: "loom-validate-gate", planes: ["memory"] },
    { script: "loom-namespace-health", planes: ["memory"] },
  ],
};

/** Whether the matcher `tools` takes `toolName`, as Claude Code decides it. */
export function matchesTool(tools, toolName) {
  if (/^[\w|]+$/.test(tools)) return tools.split("|").includes(toolName);
  return new RegExp(tools).test(toolName);
}

/** The scripts of `event` the host waits for on this payload, in this mode. */
export function waitedScripts(event, raw, env = process.env) {
  const rows = (WAITED[event] || []).filter((row) => row.planes.every((plane) => planeEnabled(plane, env)));
  if (!rows.some((row) => row.tools)) return rows.map((row) => row.script);
  let toolName = "";
  try {
    toolName = normalizePayload(JSON.parse(raw)).tool_name || "";
  } catch {
    /* no tool named: no script is wired for the call */
  }
  return rows.filter((row) => !row.tools || matchesTool(row.tools, toolName)).map((row) => row.script);
}

function run(raw, names) {
  return runHooksTogether(
    raw,
    names.map((name) => new URL(`./${name}.mjs`, import.meta.url).href),
  );
}

/** One answer for the host from what each script answered, in their order,
 *  each on a line of its own: the reasons of the gates that hold a stop as one
 *  block, else the context the scripts add as one context; null when none
 *  answered. */
export function mergedAnswer(event, answers) {
  const all = (answers || []).filter(Boolean);
  const reasons = all.filter((a) => a.decision === "block" && a.reason).map((a) => a.reason);
  if (reasons.length) return { decision: "block", reason: reasons.join("\n") };
  const texts = all.map((a) => a.hookSpecificOutput?.additionalContext).filter(Boolean);
  if (!texts.length) return null;
  return { hookSpecificOutput: { hookEventName: event, additionalContext: texts.join("\n") } };
}

/** The run's begin goes to the session's run state before the copy that asks
 *  it is started (loom-run has the rules): a SessionEnd that comes before
 *  that copy has run finds the begin, asks it and closes the run, and the
 *  copy then asks nothing. */
function keepBegin(raw) {
  try {
    if (!planeEnabled("ledger") || !runLedgerEnabled() || !resolveToken()) return;
    const payload = normalizePayload(JSON.parse(raw));
    if (payload.session_id) keepRunBegin(payload, () => resolveScope(payload.cwd || process.cwd()));
  } catch {
    /* nothing kept: the copy asks no begin, and the hook still hands off and looks up */
  }
}

async function hook(script, event, client) {
  const raw = await readStdinText();
  if (RECORDED_IN_HOOK.has(event)) {
    // Left open, a stdin its host never closes would hold this process
    // through the exit grace after the records are sent.
    process.stdin.destroy();
    return run(raw, RECORDERS[event]);
  }
  // Started first: they share what the hook looks up about the checkout below.
  const names = waitedScripts(event, raw);
  const waited = names.length ? run(raw, names) : null;
  // An agent's token is left to the copy, or at a prompt to what the hook runs
  // anyway: renewing one is a request.
  if (agentMode() || resolveToken()) {
    if (event === "UserPromptSubmit") keepBegin(raw);
    spawnDetached([script, event, client || "-"], raw, { kind: `record-${event}` });
  }
  const answer = waited ? mergedAnswer(event, await waited) : null;
  // Exits itself: a host that never closes stdin would hold the process open.
  if (answer) printHookAnswer(answer, () => process.exit(0));
  else process.exit(0);
}

async function replay(event, jobPath) {
  let raw = null;
  try {
    raw = readPrivateFile(jobPath);
  } catch {
    /* missing, or not a file of ours: nothing to record */
  }
  if (raw !== null) await run(raw, RECORDERS[event]);
  removeFile(jobPath);
}

const [, script, event, client, jobPath] = process.argv;
// Every path ends quietly: a hook never fails the host session.
if (Object.hasOwn(RECORDERS, event)) {
  if (jobPath) replay(event, jobPath).catch(() => {});
  else hook(script, event, client).catch(() => process.exit(0));
}
