#!/usr/bin/env node
// loom-error-recall — PostToolUseFailure on Bash and PowerShell (Claude Code; Codex tells no
// hook that a command failed).
//
// A shell command that failed with an environment error (a port in use, a missing package or
// variable, a refused connection) is looked up in memory: one bounded context.pack of the
// home namespace's memories and decisions, which brings the person's private notes too,
// whose query is the program, its subcommand and at most three error lines, redacted
// (lib/error-signature.mjs). The agent gets at most one record, and only when the pack is
// confident and the record names the same port, package, variable, error code or command
// (lib/error-recall.mjs). Each agent asks once for one failure between two compactions, and
// five times a session. A record that the session's start or a prompt gave may come back
// once here, where it is needed.
//
// Off the record, under `loom: no-recall`, for a memory-free subagent, in the holdout and
// while the session's recall is paused it asks nothing (lib/recall-gate.mjs).
//
//   LOOM_ERROR_RECALL=on|off           look a failed command up (the install option
//                                      `error_recall` does the same); not set: off
//   LOOM_PROMPT_CONTEXT=off            never, whatever the switch above
//   LOOM_PROMPT_RECALL_MIN_CONF=0.5    skip the records below this retrieval_confidence

import { ERROR_REQUEST_MS, ERROR_SECTIONS, claimError, errorRecord } from "../lib/error-recall.mjs";
import { errorAsk } from "../lib/error-signature.mjs";
import { checkoutRepoIds } from "../lib/file-context.mjs";
import {
  errorRecallMode,
  okBody,
  planeEnabled,
  postBoundedResult,
  readStdinJson,
  repoHeader,
  resolveScope,
  resolveServerUrl,
  resolveToken,
  runHookMain,
  scheduleExit,
} from "../lib/loom-client.mjs";
import { acceptedSections, heldCommits, recallBody, recallPayload, recallSettings } from "../lib/prompt-recall.mjs";
import { answeredCall, likelyUsedLib, mayRecall, noteAdded, noteCall, recallHeaders } from "../lib/recall-gate.mjs";
import { addShown, shown } from "../lib/shown-records.mjs";

/** When the hook gives up on git, inside the launcher's wait of 2 s. */
const GIT_UNTIL_MS = 1900;

/** The failed command's context. `wait`: the launcher's signal (loom-record), aborted once it
 *  no longer waits for the answer. */
async function answer(wait) {
  const started = performance.now();
  if (!planeEnabled("memory") || errorRecallMode() !== "on") return undefined;
  const payload = await readStdinJson();
  const ask = errorAsk(payload);
  if (!ask || !mayRecall({ payload, kind: "error" }).ok) return undefined;
  const token = resolveToken();
  const { session_id: session, agent_id: agentId } = payload;
  if (!token || !claimError(session, agentId, ask.signature)) return undefined;
  const cwd = payload.cwd || process.cwd();
  const scope = resolveScope(cwd);
  const { minConf } = recallSettings();
  const labels = recallHeaders(payload, { trigger: "error", cause: ask.cause, repoIds: checkoutRepoIds(scope, cwd) });
  const sent = await postBoundedResult(
    "context.pack",
    recallBody(scope, payload, ask.query, {
      deadlineMs: ERROR_REQUEST_MS,
      sections: ERROR_SECTIONS,
      // Their rows carry no confidence, which a stored fix needs.
      takenUp: false,
    }),
    {
      token,
      serverUrl: resolveServerUrl(),
      timeoutMs: ERROR_REQUEST_MS,
      headers: { ...repoHeader(scope), ...labels },
    },
  );
  noteCall(session, { kind: "error", answered: answeredCall(sent) });
  const res = okBody(sent);
  const accepted = acceptedSections(res, minConf);
  if (!accepted.size || wait?.aborted) return undefined;
  const left = GIT_UNTIL_MS - (performance.now() - started);
  const held = await heldCommits(res, cwd, Math.min(1000, Math.max(1, left)));
  const found = errorRecord(res, ask, {
    accepted,
    holds: (commit) => held.has(commit),
    had: shown(session, agentId, { by: "error" }),
  });
  if (!found) return undefined;
  const likely = await likelyUsedLib();
  // An answer the launcher no longer waits for is never printed: git may have taken the rest.
  if (wait?.aborted) return undefined;
  addShown(session, agentId, [found.cite], { by: "error" });
  noteAdded(session, { kind: "error", notes: 1 });
  const printed = [{ cite: found.cite, text: found.line, section: found.section }];
  likely?.noteServed(session, agentId, likely.packRecords(printed, scope.namespace), { call: payload });
  return recallPayload(found.text, "PostToolUseFailure");
}

async function main(wait) {
  try {
    return await answer(wait);
  } finally {
    scheduleExit(0);
  }
}

runHookMain(main);
