// Builds the memory.set_from_messages body of each fixture session with the Claude Code
// plugin's own functions, so the capture-precision bench (bench/capture_precision.py)
// posts what the plugin's SessionEnd hook would post.
//
// stdin:  {"captures": [{"scope": {...}, "session_id": "...", "client": "claude-code" | "codex",
//                        "turns": [{"role", "content", "timestamp"?}], "before": [...], "ended_at"?}]}
// stdout: {"bodies": [...]}, one per capture in order; null for a capture the plugin skips.
//
// One Node process builds every body of a run.

import { readFileSync } from "node:fs";

import { sessionMemoryBody, transcriptTurns } from "../integrations/claude-code-plugin/lib/session-memory.mjs";

/** A fixture turn as the Claude Code transcript row `transcriptTurns` reads. */
function transcriptRow(turn) {
  const timestamp = turn.timestamp || "";
  if (turn.role === "user") {
    return { type: "user", message: { role: "user", content: turn.content }, timestamp };
  }
  return {
    type: "assistant",
    message: { role: "assistant", content: [{ type: "text", text: turn.content }] },
    timestamp,
  };
}

function turnsOf(fixtureTurns) {
  return transcriptTurns((fixtureTurns || []).map(transcriptRow));
}

function bodyFor(capture) {
  // The plugin names its client from LOOM_CLIENT (`hookClient`): the `source:` tag and
  // the run id's prefix.
  process.env.LOOM_CLIENT = capture.client || "claude-code";
  const payload = { session_id: capture.session_id, ended_at: capture.ended_at };
  return sessionMemoryBody(capture.scope, payload, turnsOf(capture.turns), { before: turnsOf(capture.before) });
}

const input = JSON.parse(readFileSync(0, "utf8"));
const bodies = (input.captures || []).map(bodyFor);
process.stdout.write(JSON.stringify({ bodies }));
