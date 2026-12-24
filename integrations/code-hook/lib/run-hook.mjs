// Pure helpers for the loom-run hooks, the run a hook write cites and the
// refusals of a write that cites none, plus the per-session stash of recalled
// keys.
//
// One session is one Loom run. The first prompt opens it (goal = that
// prompt) and SessionEnd closes it. The hooks can say what the run set out
// to do, when it ended and what the agent said last; they never say which
// memories the agent relied on (memories_used stays the agent's own report
// through run.complete): a guess there would poison the signal the ledger
// exists to clean. What they judge from the agent's commands goes under its own
// name, memories_likely_used, which ranks nothing (lib/likely-used.mjs).

import os from "node:os";
import path from "node:path";

import { onceNotice } from "./attention.mjs";
import { hookClient } from "./hook-client.mjs";
import {
  contentText,
  envSwitch,
  redactHead,
  redactSecrets,
  resolveScope,
  resolveServerUrl,
  runPrefixFor,
} from "./loom-client.mjs";
import { OFF_GOAL } from "./off-record-gate.mjs";
import { recallLabels } from "./recall-labels.mjs";
import { readNamespaceState, readRecording } from "./recording.mjs";
import { presenceFor } from "./run-presence.mjs";
import { applyPromptSwitch, stripSwitch } from "./session-switches.mjs";
import {
  readPrivateFile,
  readSessionState,
  sessionStatePath,
  touchPrivateFile,
  writeJsonFile,
  writeSessionState,
} from "./tmp-state.mjs";

const GOAL_MAX = 2000;
const REQUEST_MAX = 8000;
const FINAL_MAX = 4000;
const SUBAGENT_MAX = 128;

/** Stable run id for a session: the ledger key every other hook (capture's
 *  observe.record, the primer) derives without state. */
export function runIdFor(sessionId, client = hookClient()) {
  const s = String(sessionId || "").trim();
  return s ? `${runPrefixFor(client)}-${s}` : "";
}

// run.begin can answer another id than the one asked for (the server makes a
// fresh one when the derived id is not ours to open). The run hook keeps the
// answer in the session's `run` state file, next to `begun`, and every hook
// reads it before deriving.
export const RUN_ID_RE = /^[\w.:-]{1,128}$/;

/** A full commit id (SHA-1 or SHA-256), the one form of a server-sent commit
 *  passed to git: any other text could read as an option. */
export const COMMIT_ID = /^[0-9a-f]{40}(?:[0-9a-f]{24})?$/;

/** The session's run state ({begun, at, run_id, start_head}, or a kept begin). A read refreshes the file's
 *  mtime, so a session still running is never swept as stale. */
export function readRunState(sessionId, tmp = os.tmpdir()) {
  const state = readSessionState("run", sessionId, { tmp });
  if (Object.keys(state).length) touchPrivateFile(sessionStatePath("run", sessionId, { tmp }));
  return state;
}

/** Mark the session's run begun, with the id run.begin answered when it is
 *  well formed and the commit the checkout was at when it began
 *  (`startHead`) when it is a full commit id; false when nothing was written. */
export function writeRunBegun(sessionId, runId, { tmp = os.tmpdir(), now = Date.now(), startHead = "" } = {}) {
  if (!String(sessionId || "").trim()) return false;
  const state = { begun: true, at: now };
  if (typeof runId === "string" && RUN_ID_RE.test(runId)) state.run_id = runId;
  if (typeof startHead === "string" && COMMIT_ID.test(startHead)) state.start_head = startHead;
  return writeJsonFile(sessionStatePath("run", sessionId, { tmp }), state);
}

/** The session's run id: the one run.begin answered, else runIdFor's. */
export function sessionRunId(sessionId, { tmp = os.tmpdir(), client = hookClient() } = {}) {
  if (!String(sessionId || "").trim()) return "";
  const stored = readRunState(sessionId, tmp).run_id;
  return typeof stored === "string" && RUN_ID_RE.test(stored) ? stored : runIdFor(sessionId, client);
}

// A hook write (the working-memory note, the scratchpad, a brief, an observation, a
// chat turn) cites the session's run as `derived_from_run`, so the server labels it
// from the reads the session's MCP calls made under that run. A write that cites none
// into a namespace that labels people's writes is refused for good, and the person is
// told once on this machine, in the words of why it cited none.
const NO_RUN_TEXT = {
  no_run_client: (ns) =>
    `Loom did not store this session's notes in ${ns}: its label_person_writes setting needs the run of each write, which this client does not send. A namespace admin turns it off in Namespace settings → Governance.`,
  ledger_off: (ns) =>
    `Loom did not store this session's notes in ${ns}: it needs the session's run, and the run ledger is off. Turn it back on (unset LOOM_RUN_LEDGER=off) and start a new session.`,
  run_not_begun: (ns) =>
    `Loom did not store this session's notes in ${ns}: it needs the session's run, which did not begin. Start a new session so its run begins.`,
};

/**
 * The run a hook write of this session cites, `{run}`, or why it cites none,
 * `{run: "", cause}`. The run is the one Claude Code's MCP entry names
 * (`X-Loom-Run-Id`, bin/loom-mcp-headers.mjs), under which the server records the
 * session's reads. None for another client, whose MCP calls carry no run
 * (`no_run_client`), with LOOM_RUN_LEDGER=off (`ledger_off`), or for a run that was not
 * begun or that run.begin answered with another id (`run_not_begun`): the reads were
 * recorded under the header's id, which is then not this session's run.
 */
export function runCitation(sessionId, { tmp = os.tmpdir(), client = hookClient(), env = process.env } = {}) {
  if (client !== "claude-code") return { run: "", cause: "no_run_client" };
  if (!runLedgerEnabled(env)) return { run: "", cause: "ledger_off" };
  const id = runIdFor(sessionId, client);
  const state = RUN_ID_RE.test(id) ? readRunState(sessionId, tmp) : {};
  const ours = state.begun === true && (typeof state.run_id !== "string" || state.run_id === id);
  return ours ? { run: id, cause: "" } : { run: "", cause: "run_not_begun" };
}

/** Whether `res` refuses a write for want of a run or a declaration: 422 with reason
 *  `derivation_required`, matched by its reason, never the code alone. Final: nothing
 *  in the session changes the answer, so the write is dropped, never resent. */
export function derivationRefused(res) {
  const detail = res?.body?.detail;
  return res?.status === 422 && detail?.code === "VALIDATION_FAILED" && detail.reason === "derivation_required";
}

/** The session's refusals ({namespace, cause}), in the order they were noted. */
function derivationRefusals(sessionId, tmp) {
  const rows = readSessionState("derivation", sessionId, { tmp }).refused;
  return Array.isArray(rows) ? rows.filter((r) => typeof r?.namespace === "string" && NO_RUN_TEXT[r.cause]) : [];
}

/** Note that the server refused this session's write `body` into its namespace for
 *  want of a run, with runCitation's `cause`, once per namespace and cause. Prints
 *  nothing: the writers run where no host reads their output, so the next prompt says
 *  it (derivationNotice). True when it was noted now. */
export function noteDerivationRefused(sessionId, body, cause, { tmp = os.tmpdir() } = {}) {
  const namespace = String(body?.namespace || "");
  if (!String(sessionId || "").trim() || !namespace || !NO_RUN_TEXT[cause]) return false;
  const refused = derivationRefusals(sessionId, tmp);
  if (refused.some((r) => r.namespace === namespace && r.cause === cause)) return false;
  return writeSessionState("derivation", sessionId, { refused: [...refused, { namespace, cause }] }, { tmp });
}

/** Whether `res` refuses this session's write `body` for want of a run
 *  (derivationRefused), noted with `cause` when it does (noteDerivationRefused). */
export function refusedForRun(res, sessionId, body, cause, opts) {
  if (!derivationRefused(res)) return false;
  noteDerivationRefused(sessionId, body, cause, opts);
  return true;
}

/** Whether this session's writes into `namespace` were refused for want of a run: the
 *  hook writers send it nothing more for the rest of the session. */
export function derivationRefusedIn(sessionId, namespace, { tmp = os.tmpdir() } = {}) {
  return derivationRefusals(sessionId, tmp).some((r) => r.namespace === namespace);
}

/** The notice of this session's first refusal not yet told on this machine, once per
 *  namespace and cause (onceNotice): {systemMessage} where the hook's answer shows the
 *  person a systemMessage (`systemMessage`, by default under Claude Code), else
 *  {line: "Tell the user once: …"} for the agent to relay. Null when none is due. */
export function derivationNotice(
  sessionId,
  { client = hookClient(), systemMessage = client === "claude-code", tmp = os.tmpdir(), durable } = {},
) {
  for (const { namespace, cause } of derivationRefusals(sessionId, tmp)) {
    const notice = {
      key: `derivation-refused:${namespace}:${cause}`,
      text: NO_RUN_TEXT[cause](namespace),
      once: true,
      machine: true,
    };
    const shown = onceNotice(notice, { systemMessage, tmp, durable });
    if (shown) return shown;
  }
  return null;
}

/** The subagent that made a call, as a run's report names it: its id whole,
 *  or "" when redaction would change it or it is too long to send whole. */
export function subagentOf(id) {
  return typeof id === "string" && id.length <= SUBAGENT_MAX && redactSecrets(id) === id ? id : "";
}

/** Body for run.begin from the first UserPromptSubmit of a session, the
 *  switch line left out and marked for `view` (`markedBegin`). */
export function beginBody(scope, payload, prompt, view = null) {
  const text = redactHead(stripSwitch(prompt || ""), Math.max(GOAL_MAX, REQUEST_MAX)).trim();
  return markedBegin(beginBodyFor(scope, payload, text, view), view);
}

// The repository is the checkout's remote as `host/owner/name`. Presence is
// named on every begin, since a begin that names none keeps the stored
// choice: `on` only once the person was told who sees it (presenceFor).
function beginBodyFor(scope, payload, text, view) {
  return {
    org: scope.org,
    namespace: scope.namespace,
    agent: scope.agent,
    session_id: String(payload.session_id || "-"),
    run_id: runIdFor(payload.session_id),
    goal: text.slice(0, GOAL_MAX) || "(empty prompt)",
    user_request: text.slice(0, REQUEST_MAX),
    environment: hookClient(),
    consumer: hookClient(),
    repo: scope.repo?.canonical ?? "",
    presence: presenceFor({ scope, serverUrl: resolveServerUrl(), view }),
    metadata: {
      project: scope.project,
      ...(scope.repo ? { repo_id: scope.repo.id, repo_slug: scope.repo.slug } : {}),
      cwd: String(payload.cwd || ""),
      tags: scope.tags || [],
      ...recallLabels(process.env, payload.session_id),
    },
  };
}

// What loom-run adds to a begin from the checkout when it sends it.
const CHECKOUT_KEYS = ["branch", "head_sha", "base_commit"];

/** `body` for a session that went off the record (`view`, a session view):
 *  marked with the number of its off spans, and while it is off its goal,
 *  request and checkout withheld and its presence off. Any other session's
 *  body as it is. */
export function markedBegin(body, view) {
  if (!view?.off && !view?.everOff) return body;
  const marked = { ...body, metadata: { ...body.metadata, off_record: true, off_record_spans: view.spans.length } };
  if (!view.off) return marked;
  const off = { ...marked, goal: OFF_GOAL, user_request: "", presence: "off" };
  for (const key of CHECKOUT_KEYS) delete off[key];
  return off;
}

/** What an off switch's confirmation names, read without a request: the
 *  session's run and conversation, the namespace's Record conversations
 *  switch and whether the token owns the namespace, as last cached. The
 *  switch is null under Cline, whose hooks record no turn: it has no Stop
 *  event, so the session has no conversation the switch could keep. */
export function switchContext(payload, client = hookClient()) {
  const scope = resolveScope(payload.cwd || process.cwd());
  const serverUrl = resolveServerUrl();
  const state = readNamespaceState(serverUrl, scope.org, scope.namespace, { ttlMs: Infinity });
  const run = readRunState(payload.session_id);
  return {
    serverUrl,
    namespace: scope.namespace,
    sessionId: String(payload.session_id || ""),
    runId: sessionRunId(payload.session_id, { client }),
    priorPrompt: Boolean(run.begun || run.attempted),
    recording:
      client === "cline"
        ? null
        : (state?.on ?? readRecording(serverUrl, scope.org, scope.namespace, { ttlMs: Infinity })),
    shared: state?.own === false,
  };
}

// What the agent is told to do with the person's line (relayContext).
const LEAD_ONLY = "The user's prompt is only a Loom switch. Reply with this line, word for word, and nothing else: ";
const LEAD_HELD = "Do not carry out the user's prompt. Reply with this line, word for word, and nothing else: ";
const LEAD_FIRST = "Start your reply with this line, word for word, then answer the rest of the prompt: ";
// Cline's agent reads the answer at its next tool call, part way into its reply.
const LEAD_LATE = "Tell the user this line, word for word: ";

/** The context for the agent where the client's prompt hook cannot block the
 *  prompt, so the person's line goes through the agent: the agent's line,
 *  then the person's line with an instruction to reply with it word for word,
 *  and nothing else when the prompt was only the switch (`sw`) or must not
 *  run (`block`), then any workstream `briefs` due; "" for none of them. A
 *  person's line of several lines (the workstream list) is relayed as "these
 *  lines": told "this line", an agent relays the first alone. */
export function relayContext({ sw, block, person, agent, briefs = [] }, client) {
  const lead = sw.kind && !sw.rest ? LEAD_ONLY : block ? LEAD_HELD : client === "cline" ? LEAD_LATE : LEAD_FIRST;
  const instruction = person.includes("\n") ? lead.replace("this line", "these lines") : lead;
  const lines = person ? [agent, instruction + person, ...briefs] : [agent, ...briefs];
  return lines.filter(Boolean).join("\n");
}

/** Apply a prompt's `loom:` switch (applyPromptSwitch) for a client whose
 *  prompt hook runs no switch action and cannot block the prompt: `context`,
 *  relayContext's; `block` and `person`, as applyPromptSwitch gives them, for
 *  a client that can stop the prompt later. */
export function promptSwitchAnswer(payload, client = hookClient()) {
  const switched = applyPromptSwitch(payload, {
    client,
    runsActions: false,
    context: () => switchContext(payload, client),
  });
  return { context: relayContext(switched, client), block: switched.block, person: switched.person };
}

/** LOOM_RUN_LEDGER=off: no run is opened, kept, reported on or closed. */
export function runLedgerEnabled(env = process.env) {
  return envSwitch("LOOM_RUN_LEDGER", true, env);
}

/** Whether the wiring of `client` runs the prompt hooks, which begin the
 *  session's run (loom-run) and apply a `loom:` switch: Claude Code's
 *  launcher, and the Codex, generic and Cline prompt hooks. */
export function promptHookWired(client) {
  return ["claude-code", "codex", "generic", "cline"].includes(client);
}

/**
 * Keep the begin a prompt is about to ask in the session's run state, before
 * anything asks it: {attempted, body, at}, plus `retry` when an earlier ask
 * of it got no final answer. A begin may commit before its answer arrives,
 * so `body` is the first one kept, which every retry re-sends, marked for
 * `view` (`markedBegin`). Null when the session's run is begun or refused.
 * `scopeOf` is called only for a first body.
 */
export function keepRunBegin(payload, scopeOf, { tmp = os.tmpdir(), now = Date.now(), view = null } = {}) {
  const prior = readRunState(payload.session_id, tmp);
  if (prior.begun || prior.refused) return null;
  const body =
    prior.attempted && prior.body
      ? markedBegin(prior.body, view)
      : beginBody(scopeOf(), payload, String(payload.prompt || ""), view);
  const state = { ...prior, attempted: true, body, at: now, ...(prior.attempted ? { retry: true } : {}) };
  writeJsonFile(sessionStatePath("run", payload.session_id, { tmp }), state);
  return state;
}

/** Claude Code SessionEnd `reason` → run status. A cleared or exited session
 *  finished as far as the ledger can tell; nothing here knows whether the
 *  task succeeded, so `outcome: "none"` keeps the hook from crediting the
 *  memories the agent may have named through the MCP tool. */
export function statusFor(reason) {
  const r = String(reason || "").toLowerCase();
  if (r === "error" || r === "crash") return "failed";
  return "completed";
}

const RETAIN_MODES = new Set(["keep", "demote", "expire"]);

/** What run.complete does to the rows the session wrote.
 *  Unset = the server default (`keep`); anything else is passed through. */
export function retainFor(env = process.env) {
  const v = String(env.LOOM_PLUGIN_RUN_RETAIN || "")
    .trim()
    .toLowerCase();
  return RETAIN_MODES.has(v) ? v : "";
}

/** Body for run.complete at SessionEnd. A session that went off the record
 *  (`view`) carries the mark, and while it is off no final text, no recalled
 *  keys and no `extras`; any other carries which store it saved to,
 *  `storeWrites` (lib/store-writes.mjs's storeWritesAtEnd, which the caller
 *  loads so that this module's other importers do not), and the fields of
 *  `extras` (the session's checks, commits and likely used keys), of which `recall`
 *  (lib/recall-gate.mjs's recallRecord) goes in the metadata. */
export function completeBody(
  scope,
  payload,
  finalText,
  env = process.env,
  recalledKeys = [],
  view = null,
  storeWrites = null,
  extras = {},
) {
  const body = {
    org: scope.org,
    namespace: scope.namespace,
    // The run's conversation, as begin sent it: a session-scoped token completes its own run.
    session_id: String(payload.session_id || "-"),
    run_id: sessionRunId(payload.session_id),
    status: statusFor(payload.reason),
    final_response: redactHead(finalText, FINAL_MAX).slice(0, FINAL_MAX),
    outcome: "none",
    metadata: { session_end_reason: String(payload.reason || "") },
  };
  const { recall, ...fields } = extras;
  const retain = retainFor(env);
  if (retain) body.retain = retain;
  if (view?.off || view?.everOff) {
    body.metadata.off_record = true;
    body.metadata.off_record_spans = view.spans.length;
  } else {
    Object.assign(body.metadata, storeWrites && { store_writes: storeWrites }, recall);
  }
  if (view?.off) {
    body.final_response = "";
    return body;
  }
  // What the session's Loom tools SERVED — never
  // memories_used, which is the agent's own reliance label.
  const recalled = [...new Set((recalledKeys || []).map((k) => String(k || "").trim()).filter(Boolean))];
  if (recalled.length) body.recalled_keys = recalled.slice(0, 500);
  return { ...body, ...fields };
}

// --- recalled-key stash ---------------------------------
// The PostToolUse capture hook records the memory keys a loom_search /
// loom_memory_get result served; the SessionEnd run hook hands them to
// run.complete(recalled_keys). One file per session in $TMPDIR, best-effort.
const RECALLED_MAX = 200;

export function recalledStashPath(sessionId, tmp = os.tmpdir()) {
  const safe = String(sessionId || "nosession").replace(/[^\w-]/g, "_");
  return path.join(tmp, `loom-recalled-${safe}.json`);
}

export function readRecalledStash(sessionId, tmp = os.tmpdir()) {
  try {
    const rows = JSON.parse(readPrivateFile(recalledStashPath(sessionId, tmp)));
    return Array.isArray(rows) ? rows.map(String).filter(Boolean) : [];
  } catch {
    return [];
  }
}

export function appendRecalledStash(sessionId, keys, tmp = os.tmpdir()) {
  const merged = [...new Set([...readRecalledStash(sessionId, tmp), ...(keys || []).map(String).filter(Boolean)])];
  writeJsonFile(recalledStashPath(sessionId, tmp), merged.slice(-RECALLED_MAX)); // best-effort
  return merged.length;
}

/** The memories a Loom tool result served, whatever the envelope: the rows of a
 *  loom_search structured payload or of a bare results list, the person's private
 *  notes beside them (`private: true`), or a memory.get result when found. */
export function servedMemoryRows(body) {
  if (!body || typeof body !== "object") return [];
  const b = body.structuredContent && typeof body.structuredContent === "object" ? body.structuredContent : body;
  const lists = [b.memory?.results, b.memory?.private_results, b.results, b.private_results];
  return [...lists.filter(Array.isArray).flat(), ...(b.found ? [b] : [])].filter(
    (row) => typeof row?.memory_key === "string" && row.memory_key && !row.memory_key.startsWith("chunk:"),
  );
}

/** The keys of those memories that the run may name: no private note's. */
export function servedMemoryKeys(body) {
  const rows = servedMemoryRows(body).filter((row) => !row.private);
  return [...new Set(rows.map((row) => row.memory_key))];
}

/** The last assistant text block in transcript JSONL objects; "" when none.
 *  Sidechain rows are skipped, and so is the client's report of a failed
 *  request (`isApiErrorMessage`): its text is an error, not a reply. */
export function lastAssistantText(objs) {
  let last = "";
  for (const o of objs || []) {
    if (!o || o.type !== "assistant" || o.isSidechain || o.isApiErrorMessage) continue;
    const content = o.message && o.message.content;
    if (typeof content === "string") {
      if (content.trim()) last = content.trim();
      continue;
    }
    if (!Array.isArray(content)) continue;
    const text = contentText(content).trim();
    if (text) last = text;
  }
  return last;
}
