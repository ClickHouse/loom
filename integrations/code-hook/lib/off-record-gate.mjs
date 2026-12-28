// The send gate: while a hook's session is off the record, the one transport
// (`requestJson` in lib/loom-client.mjs) sends only the run ledger's mark,
// a run.begin with its goal and checkout withheld and a run.complete with no
// final response, both marked `metadata.off_record`, and the run's turn and
// wait (a run.progress that carries nothing else). Everything else answers as
// a request that never reached the server.
//
// `armSendGate` runs where a hook reads its payload and sets
// LOOM_GATE_OFF in the process's environment, which the detached copies and
// flushers a hook starts inherit. A session the session rule flags
// (lib/session-protection.mjs) is gated the same way, as `protected`, and its
// held sends answer code SESSION_PROTECTED. Imports only the other
// off-the-record modules and lib/automatic-reads.mjs, which imports nothing:
// lib/loom-client.mjs imports this one.

import { opOfUrl } from "./automatic-reads.mjs";
import { offView } from "./session-switches.mjs";

export const OFF_GOAL = "(off the record)";

/** Gate this process's sends when `payload`'s session is off the record:
 *  a job the launcher stamped off, or the record (both read by `offView`). */
export function armSendGate(payload, env = process.env) {
  const view = offView(payload, { env });
  if (view.off) env.LOOM_GATE_OFF = view.protected && !view.offRecord ? PROTECTED_GATE : "1";
  else delete env.LOOM_GATE_OFF;
}

/** LOOM_GATE_OFF's value for a session the session rule alone holds. */
export const PROTECTED_GATE = "protected";

/** Gate this process's sends for the session rule, unless the person's switch
 *  already holds them. */
export function holdProtected(env = process.env) {
  if (env.LOOM_GATE_OFF !== "1") env.LOOM_GATE_OFF = PROTECTED_GATE;
}

/** The keys of a run.progress an off session sends: the run, its turn and its wait. */
export const OFF_PROGRESS_KEYS = new Set([
  "org",
  "namespace",
  "session_id",
  "run_id",
  "turn_open",
  "waiting",
  "signal_seq",
]);

/** The fields of a run.complete that say what the session did or read. */
const WITHHELD = [
  "recalled_keys",
  "memories_used",
  "memories_misled",
  "memories_likely_used",
  "checks",
  "commits",
  "pr_number",
  "summary",
];

/** Whether `op` with `body` is the ledger mark an off session may send. */
export function offAllows(op, body) {
  if (op === "run.progress") return Boolean(body) && Object.keys(body).every((k) => OFF_PROGRESS_KEYS.has(k));
  if (body?.metadata?.off_record !== true) return false;
  if (op === "run.begin")
    return (
      body.goal === OFF_GOAL &&
      body.user_request === "" &&
      body.presence !== "on" &&
      !body.branch &&
      !body.head_sha &&
      !body.base_commit
    );
  if (op === "run.complete") return body.final_response === "" && !WITHHELD.some((k) => k in body);
  return false;
}

/** null when `url` may be sent; else the answer of a request that never left
 *  the machine (code OFF_RECORD, or SESSION_PROTECTED under the session rule). */
export function sendBlocked(url, body, { env = process.env } = {}) {
  const gate = env.LOOM_GATE_OFF;
  if (gate !== "1" && gate !== PROTECTED_GATE) return null;
  const op = opOfUrl(url);
  if (op && offAllows(op, body)) return null;
  return gate === PROTECTED_GATE
    ? { status: 0, body: null, error: "session protected", code: "SESSION_PROTECTED" }
    : { status: 0, body: null, error: "off the record", code: "OFF_RECORD" };
}
