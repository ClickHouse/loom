// The run a hook write cites, the run a hook read goes under, and what the server's answer
// to a write says of it.
//
// A hook write (the working-memory note and scratchpad, a brief, an observation, a chat
// turn) cites, as `derived_from_run`, the run Claude Code's MCP connection reads under, so
// the server labels it from the reads recorded there. The headers helper notes that run
// under the session it opens the connection for (`noteConnectionRun`), and SessionStart
// hands the note to a session that keeps the connection (`startConnectionRun`). A memory
// window carries the same citation, which memory.set_from_messages does not read: the
// server takes the per-item reads that attribute its facts from the run the window names
// as X-Loom-Run-Id, the one the hooks' reads go under (readRunId, runHeader).
// Into a namespace whose label_person_writes setting is on, a personal agent's write that
// cites no run is refused: that op sends the namespace nothing more while the session
// cites none for the same cause, and the person is told once on this machine
// (`derivationNotice`).
//
// The session's `derivation` file holds one JSON line per refusal or unknown run, each
// appended whole: the writers and flushers that note them run in separate processes, and
// a rewrite of the whole file could drop a line another process added meanwhile.

import os from "node:os";

import { onceNotice } from "./attention.mjs";
import { hookClient } from "./hook-client.mjs";
import { resolveServerUrl } from "./loom-client.mjs";
import { readRunState, runIdFor, runLedgerEnabled, sessionRunId } from "./run-hook.mjs";
import {
  readPrivateFile,
  readSessionState,
  removeFile,
  sessionStatePath,
  touchPrivateFile,
  writePrivateFile,
  writeSessionState,
} from "./tmp-state.mjs";

const CONNECTION_STATE = "mcp-run";
const PERSON_WRITES = "label_person_writes";

/** Why a write cites no run, as the notice ends, `{why}` standing for the server's reason
 *  where it gave one. A session a /clear opens keeps the connection and the run it reads
 *  under, so only a restart of Claude Code gives a new one. */
const NO_RUN_TEXT = {
  no_run_client: "this client sends none. A namespace admin turns the setting off in Namespace settings → Governance.",
  ledger_off: "the run ledger is off. Turn it back on (unset LOOM_RUN_LEDGER=off) and restart Claude Code.",
  connection_run:
    "Claude Code's Loom connection reads under no run this session can cite. Restart Claude Code so its connection opens for the session.",
  run_not_begun: "the session's run has not begun yet. What the session writes once it has is stored.",
  run_refused: "the server refused to open the session's run{why}. Restart Claude Code once that is fixed.",
  run_unknown: "the server has no record of the session's run that this token may cite. Restart Claude Code.",
};

/** What each hook write stores, as the notice names it. */
const WRITE_WORDS = {
  "working_memory.set": "working-memory note",
  "working_memory.append": "scratchpad",
  "session.brief_save": "brief",
  "conversation.append": "chat turns",
  "observe.record": "observations",
  "observe.crystallize": "observations",
  "memory.set_from_messages": "session memories",
};

/** Note that the MCP connection opened for `sessionId` reads under `run`, the
 *  X-Loom-Run-Id the headers helper sent ("" for none). */
export function noteConnectionRun(sessionId, run, { tmp = os.tmpdir() } = {}) {
  const session = String(sessionId || "");
  return Boolean(session) && writeSessionState(CONNECTION_STATE, session, { run: String(run || ""), session }, { tmp });
}

/** SessionStart: the connection the session reads through. A start in a client that ran
 *  `hostSession` before it keeps that session's connection (a /clear, a resume inside the
 *  client), so the session takes its note; a client's first start gets a new connection,
 *  whose helper notes it once this start has published the session, so no note stands
 *  before that. The same session keeps its own (a compaction). */
export function startConnectionRun(sessionId, hostSession, { tmp = os.tmpdir() } = {}) {
  const sid = String(sessionId || "");
  if (!sid || hostSession === sid) return;
  const kept = hostSession ? readSessionState(CONNECTION_STATE, hostSession, { tmp }) : {};
  if (kept.session) writeSessionState(CONNECTION_STATE, sid, kept, { tmp });
  else removeFile(sessionStatePath(CONNECTION_STATE, sid, { tmp }));
}

/** The run the session's MCP connection reads under, {run, session} with the session it
 *  is the run of, as the helper noted it; null where it noted none. A read refreshes the
 *  note's mtime, so a long session's note is never swept as stale. */
function connectionRun(sessionId, tmp) {
  const { run, session } = readSessionState(CONNECTION_STATE, sessionId, { tmp });
  if (typeof session !== "string" || !run || run !== runIdFor(session, "claude-code")) return null;
  touchPrivateFile(sessionStatePath(CONNECTION_STATE, sessionId, { tmp }));
  return { run, session };
}

/**
 * The run a hook write of this session cites: {run, cause: ""} for the run Claude Code's
 * MCP connection reads under, once run.begin answered that id for its session (a run that
 * ended since stays cited: the server keeps its reads). Else {run: "", cause, why?}: another
 * client, whose MCP calls carry no run (`no_run_client`); LOOM_RUN_LEDGER=off
 * (`ledger_off`); a connection the helper noted no run of this session for, whose run
 * the server opened under another id, or that a /clear or a resume kept from a session
 * whose run never begins (`connection_run`); a begin not answered yet (`run_not_begun`)
 * or refused (`run_refused`, `why` the server's reason); a run the server has no record
 * of that the writer may cite (`run_unknown`).
 */
export function runCitation(sessionId, { tmp = os.tmpdir(), client = hookClient(), env = process.env } = {}) {
  const none = (cause, why = "") => ({ run: "", cause, ...(why ? { why } : {}) });
  if (client !== "claude-code") return none("no_run_client");
  if (!runLedgerEnabled(env)) return none("ledger_off");
  const conn = connectionRun(sessionId, tmp);
  if (!conn) return none("connection_run");
  if (derivationState(sessionId, tmp).unknown.includes(conn.run)) return none("run_unknown");
  const state = readRunState(conn.session, tmp);
  if (state.run_id === conn.run) return { run: conn.run, cause: "" };
  if (state.refused) return none("run_refused", typeof state.why === "string" ? state.why : "");
  if (state.begun || state.run_id) return none("connection_run");
  // The session a kept connection was opened for takes no more prompts: its run begins
  // only while a begin it asked may still be answered, which its end settles (`ended`).
  const pending = conn.session === sessionId || (state.attempted && !state.ended);
  return none(pending ? "run_not_begun" : "connection_run");
}

/** The run a hook's read goes under (`X-Loom-Run-Id`): the one the session's writes cite
 *  (runCitation), so what the read served labels them, else the session's own
 *  (sessionRunId). After a /clear that is the cleared session's run, as for the
 *  connection's tool calls. */
export function readRunId(sessionId, opts = {}) {
  return runCitation(sessionId, opts).run || sessionRunId(sessionId, opts);
}

/** The header that names `runId` as the request's run; {} for none. */
export function runHeader(runId) {
  return runId ? { "x-loom-run-id": runId } : {};
}

/** The header that files a hook read's receipts under readRunId's run (the ledger's run
 *  label, never a read filter); {} without a session. */
export function runLabelHeaders(sessionId, opts = {}) {
  if (!String(sessionId || "").trim()) return {};
  return runHeader(readRunId(sessionId, opts));
}

/** The 422 VALIDATION_FAILED `reason` of `res`, "" for any other answer. */
function refusalReason(res) {
  const detail = res?.body?.detail;
  return res?.status === 422 && detail?.code === "VALIDATION_FAILED" ? String(detail.reason || "") : "";
}

/** Whether `res` refuses a write for want of a run in a namespace whose
 *  label_person_writes setting is on: 422 `derivation_required` naming that setting,
 *  matched by the reason and the setting, never by the code alone. It stands while the
 *  session cites no run for the same cause. One that names no setting is the bot rules'
 *  refusal of that write alone (declarationRefused). */
export function derivationRefused(res) {
  return refusalReason(res) === "derivation_required" && res.body.detail.setting === PERSON_WRITES;
}

/** Whether `res` says the run the write cites is none its writer may cite:
 *  422 `derivation_unknown`. */
export function derivationUnknown(res) {
  return refusalReason(res) === "derivation_unknown";
}

/** Whether `res` is the bot rules' refusal of a write's `labels: []` (content from
 *  outside Loom) after its writer's runs read another namespace: 422
 *  `derivation_required` naming no setting. */
function declarationRefused(res) {
  return refusalReason(res) === "derivation_required" && !res.body.detail.setting;
}

const CAPTURE_OP = "memory.set_from_messages";

/** Whether `res` refuses a session capture sent with `proposed` (capture review) because
 *  the per-item reads of its session attribute it: 403 `review_required`. Its facts are
 *  stored apart from the namespace's other readers, and nothing stored apart is held for
 *  review. */
function reviewRefused(res) {
  const detail = res?.body?.detail;
  return res?.status === 403 && detail?.code === "AUTH_INSUFFICIENT" && detail.reason === "review_required";
}

const derivationPath = (sessionId, tmp) => sessionStatePath("derivation", sessionId, { ext: ".jsonl", tmp });

/** The session's derivation file, its lines folded: {refused: [{op, namespace, org,
 *  server, cause, why?}], unknown: [run]}. A torn line is skipped. */
function derivationState(sessionId, tmp) {
  const state = { refused: [], unknown: [] };
  let text = "";
  try {
    text = readPrivateFile(derivationPath(sessionId, tmp));
  } catch {
    return state;
  }
  for (const line of text.split("\n")) {
    if (!line) continue;
    try {
      const { refused: r, unknown: run } = JSON.parse(line);
      if (typeof r?.op === "string" && typeof r.namespace === "string" && NO_RUN_TEXT[r.cause]) state.refused.push(r);
      if (typeof run === "string" && run) state.unknown.push(run);
    } catch {
      // A torn line notes nothing: the next answer that says the same notes it again.
    }
  }
  return state;
}

/** Append `entry` to the session's derivation file; true when it was written. */
function noteDerivation(sessionId, entry, tmp) {
  try {
    writePrivateFile(derivationPath(sessionId, tmp), `${JSON.stringify(entry)}\n`, { append: true });
    return true;
  } catch {
    return false;
  }
}

/** Note that the server `serverUrl` refused this session's write `body` of `op` for want
 *  of a run, with why it cited none (`noRun`, runCitation's {cause, why}), once per op,
 *  namespace and cause. The org and the server go with it, for the notice's marker. Prints
 *  nothing: the writers run where no host reads their output, so the next prompt says it
 *  (derivationNotice). True when it was noted now. */
export function noteDerivationRefused(
  sessionId,
  op,
  body,
  { cause, why = "" } = {},
  { tmp = os.tmpdir(), serverUrl = resolveServerUrl() } = {},
) {
  const namespace = String(body?.namespace || "");
  if (!String(sessionId || "").trim() || !namespace || !NO_RUN_TEXT[cause]) return false;
  const { refused } = derivationState(sessionId, tmp);
  if (refused.some((r) => r.op === op && r.namespace === namespace && r.cause === cause)) return false;
  const row = { op, namespace, org: String(body.org || ""), server: String(serverUrl), cause, ...(why ? { why } : {}) };
  return noteDerivation(sessionId, { refused: row }, tmp);
}

/** Whether this session's writes of `op` into `namespace` stay refused: the server refused
 *  one for want of a run, and `citation` (runCitation's) still cites none for that cause.
 *  A run that has begun since is cited, and the writes go again. */
export function derivationRefusedIn(sessionId, op, namespace, citation, { tmp = os.tmpdir() } = {}) {
  if (citation.run) return false;
  const { refused } = derivationState(sessionId, tmp);
  return refused.some((r) => r.op === op && r.namespace === namespace && r.cause === citation.cause);
}

/** `body` without its field `key`. */
function without(body, key) {
  const { [key]: _dropped, ...rest } = body;
  return rest;
}

const RUN_UNKNOWN = { cause: "run_unknown" };

/**
 * Send the hook write `body` of `op` through `post(op, body)`, which answers a WireResult,
 * and settle what the answer says of its run. A cited run the server holds no record of
 * that the writer may cite (`derivation_unknown`: one begun while the server recorded no
 * runs, say) is cited no more this session (runCitation's `run_unknown`), and the write
 * goes once more without it. A `labels: []` the bot rules refuse because the writer's runs
 * read another namespace goes once more without `labels`, so the server labels the write
 * from those reads. A session capture sent with `proposed` that the server refuses because
 * those reads attribute it (reviewRefused) goes once more without `proposed` and with
 * `per_item_outcome: "kept"`, so what the person asked to review is kept in their own scope
 * and labelled for no other reader, however the run's reads (a concurrent hook can add to
 * them) settle by the resend. A refusal for want of a run is noted (noteDerivationRefused).
 * `noRun` ({cause, why}) says why a body with no `derived_from_run` cites none. Resolves to
 * {res, refused, sent}, `sent` the body as the last request carried it.
 */
export async function sendCited(post, op, body, sessionId, noRun, { tmp = os.tmpdir() } = {}) {
  const run = body?.derived_from_run;
  const known = !run || !derivationState(sessionId, tmp).unknown.includes(run);
  let [sent, noRunNow] = known ? [body, noRun] : [without(body, "derived_from_run"), RUN_UNKNOWN];
  let res = await post(op, sent);
  if (run && known && derivationUnknown(res)) {
    if (String(sessionId || "").trim()) noteDerivation(sessionId, { unknown: run }, tmp);
    [sent, noRunNow] = [without(sent, "derived_from_run"), RUN_UNKNOWN];
    res = await post(op, sent);
  }
  if (sent?.labels?.length === 0 && declarationRefused(res)) {
    sent = without(sent, "labels");
    res = await post(op, sent);
  }
  if (op === CAPTURE_OP && sent?.proposed === true && reviewRefused(res)) {
    sent = { ...without(sent, "proposed"), per_item_outcome: "kept" };
    res = await post(op, sent);
  }
  const refused = derivationRefused(res);
  if (refused) noteDerivationRefused(sessionId, op, sent, noRunNow, { tmp });
  return { res, refused, sent };
}

/** A flusher job's `derivation` (lib/flush-job.mjs) for this session's writes that cite
 *  `citation`'s run or none: the session, and why they cite none. */
export function derivationOf(sessionId, { cause, why }) {
  return { session_id: String(sessionId || ""), cause, ...(why ? { why } : {}) };
}

/** `words` as one phrase: "a", "a and b", "a, b and c". */
function spoken(words) {
  return words.length > 1 ? `${words.slice(0, -1).join(", ")} and ${words.at(-1)}` : words[0];
}

/** The notice of this session's first refusal not yet told on this machine, once per
 *  server, org, namespace and cause (onceNotice), naming what the session's hooks did not
 *  store there and why: {systemMessage} where the hook's answer shows the person a
 *  systemMessage (`systemMessage`), else {line: "Tell the user once: …"} for the agent to
 *  relay. Null when none is due. Told in a client other than Claude Code (`client`), the
 *  cause is that the client sends no run: a writer the generic wiring runs with no client
 *  name takes itself for Claude Code and notes Claude Code's causes. */
export function derivationNotice(sessionId, { systemMessage, tmp = os.tmpdir(), durable, client = hookClient() } = {}) {
  const due = new Map();
  for (const noted of derivationState(sessionId, tmp).refused) {
    const r = client === "claude-code" ? noted : { ...noted, cause: "no_run_client", why: "" };
    const key = `derivation-refused:${r.server}|${r.org}|${r.namespace}:${r.cause}`;
    const group = due.get(key) ?? { ...r, words: new Set() };
    group.words.add(WRITE_WORDS[r.op] ?? "writes");
    due.set(key, group);
  }
  for (const [key, { namespace, cause, why, words }] of due) {
    const text =
      `Loom did not store this session's ${spoken([...words])} in ${namespace}: its ${PERSON_WRITES} setting ` +
      `labels each write from the run it cites, and ${NO_RUN_TEXT[cause].replace("{why}", () => (why ? ` (${why})` : ""))}`;
    const shown = onceNotice({ key, text, once: true, machine: true }, { systemMessage, tmp, durable });
    if (shown) return shown;
  }
  return null;
}
