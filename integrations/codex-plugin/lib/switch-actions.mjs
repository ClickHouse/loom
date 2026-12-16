// What a `loom:` switch does beyond the session record. applyPromptSwitch
// (lib/session-switches.mjs) stays synchronous and makes no request; a switch
// that sends something comes back as its `action`, which the prompt hook runs
// here, within SWITCH_ACTION_MS, and answers with the lines it returns.
//
//   loom: save   hands the session's turns since the memory cursor to
//                extraction at once (memoryHandOff, trigger "save": no due
//                rule, inline, tagged save:<id>), then its brief window, as a
//                Stop would. The flusher writes what the save kept to the
//                session's notices file (lib/save-report.mjs), which a later
//                prompt reports.
//   loom: save "<text>"
//                writes that text as one memory the person said (memory.set,
//                no model call) under a key the text decides, so a resend
//                restates the same row, and answers with the key at once.
//   loom: work <name>, work new <name>, work close
//                bind the session to the workstream brief `work/<name>`
//                (lib/session-lineage.mjs), create it, or close it and unbind.
//                Before the binding changes, the turns since the brief cursor
//                go to the brief they belong to (`leave`). A continued
//                workstream's brief goes to the notices file, which the next
//                prompt that reaches the model gives the agent, unless the
//                binding moves first.
//
// Imported by the prompt hooks only (hooks/loom-record.mjs,
// hooks/loom-session-switch.mjs): lib/session-switches.mjs is in the code
// hook's bundle and must not import this.

import crypto from "node:crypto";

import { bodyOf, outcomeOf, reasonOf } from "./flush-job.mjs";
import {
  envSwitch,
  git,
  planeEnabled,
  postBoundedResult,
  redactSecrets,
  requestTimeoutMs,
  resolveScope,
  resolveToken,
} from "./loom-client.mjs";
import { recalledDataBlock } from "./prompt-recall.mjs";
import { sessionRunId } from "./run-hook.mjs";
import { msOf, plain } from "./run-intent.mjs";
import { NOTICE_LINE_MAX, appendNotice, failedLine, forgetBriefs, noticeBytes, noticesPath } from "./save-report.mjs";
import { briefBody, briefBranch, briefEnabled, resolveBriefKey, spokenAge } from "./session-brief.mjs";
import { briefHandOff, memoryHandOff, newWindowId, workTags } from "./session-handoff.mjs";
import { boundWorkName, setSessionWork } from "./session-lineage.mjs";
import { captureTags } from "./session-memory.mjs";
import { REST_HELD, WORK_UNREACHABLE, actionFailedLine, osaDistance } from "./session-switches.mjs";

/** The most a switch's action takes before the hook answers. */
export const SWITCH_ACTION_MS = 12_000;
/** The bound of a save's post: an inline extraction, under the proxy's and the model's timeouts. */
export const SAVE_TIMEOUT_MS = 120_000;
/** How long a save waits for another hand-off's memory lease. */
export const SAVE_LEASE_WAIT_MS = 2_000;
/** A save's requests name it, so its cost and use can be counted. */
export const SAVE_HEADERS = { "x-loom-hook-name": "loom-save" };
// From this age, in the whole minutes spokenAge prints, turns handed off are
// findable: the line stops saying they may not be yet.
const FINDABLE_MINUTES = 10;
// A verbatim save's key: its slug at most this long, then the hash, within 64 characters.
const SLUG_CHARS = 50;
// The quoted text a verbatim save's answer shows.
const HEAD_CHARS = 60;

/** The most characters a workstream's brief notice holds. */
export const BRIEF_NOTICE_MAX = 2_000;
// The close names a missing workstream's line offers, and the workstreams listed to find them.
const CLOSE_NAMES = 3;
const LIST_LIMIT = 50;
// The branches a workstream's line names before ", …".
const BRANCHES_SHOWN = 5;
// The longest branch, repository or person a line takes from the server.
const FIELD_MAX = 200;

const DEPS = { memoryHandOff, briefHandOff, resolveToken, setSessionWork, post: postBoundedResult };

/** @typedef {{person: string, agent: string, startedId: string}} ActionAnswer
 *  `agent` "" gives the agent the person's line; `startedId` is the save a
 *  window save started on this prompt, which gets no line until a later one. */

const answer = (person, startedId = "") => ({ person, agent: "", startedId });

const startedLine = (r) =>
  r.offLeftOut
    ? `Loom: saving this session's last ${r.turns} turns now (off-the-record turns left out). Loom reports what was kept at your next prompt.`
    : `Loom: saving this session's last ${r.turns} turns now. Loom reports what was kept at your next prompt.`;

/** The line for a save with nothing new since a hand-off `ageMs` ago. */
const nothingLine = (ageMs) =>
  `Loom: nothing to save. Loom took this session's turns ${spokenAge(ageMs)} ago${Math.round(ageMs / 60_000) < FINDABLE_MINUTES ? "; they can take a minute to be findable" : ""}. To keep one sentence as written, type loom: save "<sentence>".`;
const FEW_LINE = "Loom: nothing to save yet; this session has fewer than 2 turns.";
const MEMORY_OFF_LINE = "Loom: session memory is off here, so nothing was saved.";
const SECRET_LINE = "Loom: that text looks like it holds a secret; nothing was kept.";

/** `promise`'s value, or undefined once `deadline` (epoch ms) has passed. */
async function within(promise, deadline) {
  let timer;
  const late = new Promise((resolve) => {
    timer = setTimeout(resolve, Math.max(0, deadline - Date.now()));
  });
  try {
    return await Promise.race([promise, late]);
  } finally {
    clearTimeout(timer);
  }
}

/**
 * The window form of `loom: save`: the memory hand-off, then
 * the brief's, whatever the first answered, since each has its own cursor and
 * bar. A busy brief lease skips the brief.
 * @returns {Promise<ActionAnswer>}
 */
export async function saveWindow(payload, { view, env, now, deadline, deps }) {
  if (!planeEnabled("memory", env) || !envSwitch("LOOM_SESSION_MEMORY", true, env) || !deps.resolveToken()) {
    return answer(MEMORY_OFF_LINE);
  }
  const id = newWindowId();
  const r = await within(
    deps.memoryHandOff("save", payload, {
      view,
      id,
      extraTags: [`save:${id}`],
      defer: false,
      timeoutMs: SAVE_TIMEOUT_MS,
      headers: SAVE_HEADERS,
      leaseWaitMs: SAVE_LEASE_WAIT_MS,
    }),
    deadline,
  );
  if (briefEnabled(env) && Date.now() < deadline) {
    await within(deps.briefHandOff("save", payload, { view, headers: SAVE_HEADERS }), deadline);
  }
  if (r?.status === "sent") return answer(startedLine(r), r.id);
  // Another hand-off holds the lease: it is sending these turns, since its start.
  if (r?.status === "busy") return answer(nothingLine(now - (r.busySince ?? now)));
  // Too little since the cursor: "too few turns" only where no hand-off ever ran.
  if (r?.status === "nothing") return answer(r.lastAt ? nothingLine(now - r.lastAt) : FEW_LINE);
  // A spawn that failed, or a hand-off still running at the deadline.
  return answer(failedLine("could not start the hand-off"));
}

/** The key of a verbatim save: `said_<slug>_<8 hex>`, or `said_<8 hex>` for
 *  a text with no ASCII letter or digit. The slug is the text's [a-z0-9]+
 *  words, lowercased, joined by "_" and cut to SLUG_CHARS with no trailing
 *  "_"; the hex is the start of sha1(`org|namespace|text`), so the same text
 *  sent again in one namespace restates the same row. */
export function verbatimKey(org, namespace, text) {
  const slug = (text.toLowerCase().match(/[a-z0-9]+/g) ?? []).join("_").slice(0, SLUG_CHARS).replace(/_$/, "");
  const hex = crypto.createHash("sha1").update(`${org}|${namespace}|${text}`).digest("hex").slice(0, 8);
  return slug ? `said_${slug}_${hex}` : `said_${hex}`;
}

/** `text`'s first HEAD_CHARS characters, with "…" only when it was cut. */
function headOf(text) {
  const chars = [...text];
  return chars.length > HEAD_CHARS ? `${chars.slice(0, HEAD_CHARS).join("")}…` : text;
}

/** The person's line for a verbatim save's memory.set answer `res`. */
function verbatimLine(res, text, key) {
  const outcome = outcomeOf(res);
  if (outcome === "refused") return `Loom: not kept: ${reasonOf(res)}.`;
  // An unknown outcome may have kept it: a resend restates the same key.
  if (outcome !== "ok") return "Loom could not reach the server; nothing was kept. Send it again.";
  const kept = res.body.memory_key || key;
  // A merge wrote nothing, and the row that holds the text may be another writer's: no delete offered.
  if (res.body.noop) return `Loom already holds this as ${res.body.merged_into_key || kept}; nothing new was kept.`;
  const review =
    res.body.status === "proposed" || (res.body.advisories ?? []).some((a) => String(a).startsWith("review_required:"));
  return `Loom kept: "${headOf(text)}" (${kept})${review ? "; it waits for review" : ""}. Not meant? Ask the agent to delete ${kept}.`;
}

/**
 * The verbatim form of `loom: save`: `sw.text` as one memory the person
 * said, tagged as this session's captures are, with no model call. A text
 * with a secret in it is not sent. LOOM_SESSION_MEMORY=off does not stop it:
 * the person writes it, it is no capture.
 * @returns {Promise<ActionAnswer>}
 */
export async function saveVerbatim(payload, sw, { view, env, deadline, deps }) {
  const token = deps.resolveToken();
  if (!planeEnabled("memory", env) || !token) return answer(MEMORY_OFF_LINE);
  const { text } = sw;
  if (redactSecrets(text, token) !== text) return answer(SECRET_LINE);
  const scope = resolveScope(payload.cwd);
  const key = verbatimKey(scope.org, scope.namespace, text);
  const sid = String(payload.session_id ?? "").trim();
  const body = {
    org: scope.org,
    namespace: scope.namespace,
    agent: scope.agent,
    ...(sid && { session_id: sid, run_id: sessionRunId(sid) }),
    memory_key: key,
    value: text,
    memory_type: "semantic",
    tags: [
      ...captureTags(scope, payload, { token }),
      ...workTags(view, scope),
      "source_role:user",
      `save:${newWindowId()}`,
    ],
  };
  const res = await deps.post("memory.set", body, {
    token,
    timeoutMs: Math.min(requestTimeoutMs(), deadline - Date.now()),
    headers: SAVE_HEADERS,
  });
  return answer(verbatimLine(res, text, key));
}

// --- loom: work ----------------------------------------------------------------

// A work switch's lines. A part whose value is empty is left out with its
// separator. No template literal nests another: the census of sends
// (tests/unit/session_content_senders.py) reads a template to its next backtick.
const fromPart = (repo) => (repo ? ` from ${repo}` : "");
const branchesPart = (branches) => (branches ? `; branches: ${branches}` : "");
const leavesPart = (old) => (old ? `; this session leaves ${old}, whose turns so far stay with ${old}` : "");
const orList = (names) => (names.length > 1 ? `${names.slice(0, -1).join(", ")} or ${names.at(-1)}` : names[0]);
const meantPart = (close) => (close.length ? ` Did you mean ${orList(close)}?` : "");
const repositoryPart = (repo) => (repo ? `repository ${repo}, ` : "");
const byPart = (person) => (person ? `by ${person} ` : "");
const busyPart = (old) => (old ? `${old}'s brief` : "this branch's brief");

const continueLine = (name, age, repo, branches) =>
  `Loom: this session continues ${name} (saved ${age} ago${fromPart(repo)}${branchesPart(branches)}). The agent gets its brief with your next prompt.`;
const reopenedLine = (name, age, branches, old) =>
  `Loom: reopened ${name} (closed ${age} ago${branchesPart(branches)})${leavesPart(old)}. The agent gets its brief with your next prompt; its next steps may be out of date.`;
const movingLine = (old, name) =>
  `Loom: this session moves from ${old} to ${name}; its turns so far stay with ${old}. The agent gets ${name}'s brief with your next prompt.`;
const notFoundLine = (name, close) =>
  `Loom: no workstream named ${name}.${meantPart(close)} To start a new one, type: loom: work new ${name}`;
const startedWorkLine = (name, old) =>
  `Loom: started workstream ${name}${leavesPart(old)}. Other sessions can continue it now with loom: work ${name}.`;
const newFailedLine = (name, reason) => `Loom couldn't start ${name} (${reason}). Nothing changed.`;
const existsLine = (name, repo, person, age) =>
  `Loom: ${name} already exists (${repositoryPart(repo)}last saved ${byPart(person)}${age} ago). To continue it, type: loom: work ${name}. For separate work, pick another name.`;
const existsClosedLine = (name, age) =>
  `Loom: ${name} exists and is closed (last saved ${age} ago). To reopen it, type: loom: work ${name}. For new work, pick another name.`;
const sameLine = (name) => `Loom: this session already continues ${name}; nothing changed.`;
const OLDER_LINE = "Loom: workstreams need a newer Loom server; nothing changed.";
const closedLine = (name) =>
  `Loom: closed ${name}. This session's brief goes back to the branch brief. Type loom: work ${name} to reopen it.`;
const CLOSE_NONE_LINE = "Loom: this session has no workstream; nothing changed.";
const refusedLine = (reason) => `Loom couldn't look up or change workstreams (${reason}). Nothing changed.`;
const busyLine = (old) => `Loom: still saving ${busyPart(old)}; nothing changed. Send the switch again in a minute.`;

/** True for an older server's answer to an op it does not serve: FastAPI's
 *  404 with a string detail, unlike a coded 404. */
function olderServer(res) {
  return res?.status === 404 && typeof res.body?.detail === "string";
}

/** The line for a failed request: the server's reason when it refused. */
const failedWork = (res) => (outcomeOf(res) === "refused" ? refusedLine(reasonOf(res)) : WORK_UNREACHABLE);

/** The line for a brief_close that did not happen. An older server serves no
 *  brief_close, and one whose fleet still runs a build without workstream
 *  marks answers 503 OVERLOADED. */
const closeFailed = (c) =>
  olderServer(c) || (c?.status === 503 && c.body?.detail?.code === "OVERLOADED") ? OLDER_LINE : failedWork(c);

/** The last `/` segment of a repository slug, or "". */
function repoName(slug) {
  return plain(
    String(slug ?? "")
      .split("/")
      .at(-1),
    FIELD_MAX,
  );
}

/** The subject of `human:<subject>` or `process:<subject>`. */
function actorName(actor) {
  const s = String(actor ?? "");
  return plain(s.slice(s.indexOf(":") + 1), FIELD_MAX);
}

/** The branches a brief_get answer names, at most BRANCHES_SHOWN, then ", …";
 *  an older server serves only the newest revision's `branch`. */
function branchList(g) {
  const all = (g.branches?.length ? g.branches : [g.branch].filter((b) => b && b !== "HEAD")).map((b) =>
    plain(b, FIELD_MAX),
  );
  return all.length > BRANCHES_SHOWN ? `${all.slice(0, BRANCHES_SHOWN).join(", ")}, …` : all.join(", ");
}

/** The repository a brief was saved from, else its project (the checkout
 *  directory's name) when it stores none. */
const briefRepo = (g) => repoName((g.repos ?? []).at(-1) ?? "") || plain(g.project, FIELD_MAX);

/** How long ago the server time `at` is, in spokenAge's words. */
const ageOf = (at, now) => spokenAge(now - msOf(at));

/** Up to `n` of `names` near `name`: within OSA distance 2 of it, or sharing
 *  its first 4 characters; nearest first. */
function closeNames(name, names, n) {
  const prefix = name.length >= 4 ? name.slice(0, 4) : null;
  return [...new Set(names)]
    .filter((other) => other !== name)
    .map((other) => [osaDistance(name, other), other])
    .filter(([d, other]) => d <= 2 || (prefix && other.startsWith(prefix)))
    .sort(([da, a], [db, b]) => da - db || (a < b ? -1 : a > b ? 1 : 0))
    .slice(0, n)
    .map(([, other]) => other);
}

const oneLine = (item) =>
  String(item ?? "")
    .replace(/\s+/g, " ")
    .trim();

/** The data lines of a brief notice; "" when the brief holds none of them. */
function noticeData({ goal, status, next, open }) {
  return [
    goal && `Goal: ${goal}`,
    status && `Status: ${status}`,
    next.length && ["Next steps:", ...next.map((x) => `- ${x}`)].join("\n"),
    open.length && ["Open questions:", ...open.map((x) => `- ${x}`)].join("\n"),
  ]
    .filter(Boolean)
    .join("\n");
}

/**
 * The brief notice for the brief_get answer `g` (with sections) of `key`: a
 * header with the key, then the brief's goal, status, next steps and open
 * questions in a recalled-data block, since another member may have written
 * them. Within BRIEF_NOTICE_MAX characters and, as the `brief` event `{id,
 * key, at}`, NOTICE_LINE_MAX bytes: open questions go from the last, then
 * next steps, then the status and the goal are each cut to the longest
 * prefix that fits. Only the values are cut, so the header and the block's
 * close tag stay whole.
 */
export function briefNotice(g, { id, key, at }) {
  const s = g.sections ?? {};
  const list = (items) => (Array.isArray(items) ? items.map(oneLine).filter(Boolean) : []);
  const cut = {
    goal: String(s.goal ?? "").trim(),
    status: String(s.status ?? "").trim(),
    next: list(s.next_steps),
    open: list(s.open_questions),
  };
  const header =
    `Loom workstream brief ${key} (revision ${Number(g.revision) || 0}, saved ${ageOf(g.updated_at, at)} ago). ` +
    `This is where the work stood, not a source of facts; load the whole brief with session.brief_get brief_key=${key}.`;
  const render = () => {
    const data = noticeData(cut);
    return data ? `${header}\n${recalledDataBlock(data)}` : header;
  };
  const fits = () => {
    const text = render();
    return text.length <= BRIEF_NOTICE_MAX && noticeBytes({ e: "brief", id, key, text, at }) <= NOTICE_LINE_MAX;
  };
  while (!fits() && (cut.open.length || cut.next.length)) (cut.open.length ? cut.open : cut.next).pop();
  for (const field of ["status", "goal"]) {
    if (fits()) break;
    const chars = Array.from(cut[field]);
    const take = (n) => {
      cut[field] = n > 0 ? `${chars.slice(0, n).join("")}…` : "";
      return fits();
    };
    // The longest prefix that fits, of at most all but one character.
    let lo = 0;
    let hi = chars.length - 1;
    while (lo < hi) {
      const mid = Math.ceil((lo + hi) / 2);
      if (take(mid)) lo = mid;
      else hi = mid - 1;
    }
    take(lo);
  }
  return render();
}

/**
 * A work switch (`action.sw`): `loom: work new <name>`, `loom: work <name>`
 * or `loom: work close`. A request that fails, a busy brief lease or a
 * binding that cannot be recorded changes nothing on this machine.
 * @returns {Promise<ActionAnswer>}
 */
async function workAction(action, payload, { view, env, now, deadline, deps }) {
  const { sw } = action;
  const sid = String(payload.session_id ?? "");
  const cwd = String(payload.cwd || process.cwd());
  const scope = resolveScope(cwd);
  const old = boundWorkName(view, scope);
  if (sw.op === "close" && !old) return answer(CLOSE_NONE_LINE);
  const unable = !planeEnabled("memory", env)
    ? "the memory plane is off here"
    : !deps.resolveToken()
      ? "no Loom token"
      : "";
  if (unable) return answer(sw.op === "new" ? newFailedLine(sw.name, unable) : refusedLine(unable));
  // Each request names its op where it is sent, so the census of sends reads it.
  const body = (extra) => ({
    org: scope.org,
    namespace: scope.namespace,
    agent: scope.agent,
    session_id: sid,
    ...extra,
  });
  const requestOpts = () => ({ timeoutMs: Math.max(1, Math.min(requestTimeoutMs(), deadline - Date.now())) });
  // Once the binding moves, a brief still owed is of a workstream the session
  // left: a blocked switch prompt delivers none, so a later prompt would.
  const bind = (name) => {
    const work = name && { name, org: scope.org, namespace: scope.namespace, at_ms: now };
    if (!deps.setSessionWork(payload, work, { client: action.client, now, env })) return false;
    forgetBriefs(sid, now);
    return true;
  };
  // The turns before the switch go to the brief they belong to, before the
  // binding changes the key a save resolves. The cursor moves past them
  // whatever the hand-off answers, so they never go to the new brief. The
  // lease wait leaves one request bound for the post after it.
  const leave = async () => {
    if (!briefEnabled(env) || String(env.LOOM_SESSION_BRIEF_KEY || "").trim()) return { status: "nothing" };
    return deps.briefHandOff("save", payload, {
      view,
      key: resolveBriefKey({ env, view, scope, branch: briefBranch(cwd) }),
      headers: SAVE_HEADERS,
      leaseWaitMs: Math.min(SAVE_LEASE_WAIT_MS, Math.max(0, deadline - Date.now() - requestTimeoutMs())),
      rollback: false,
    });
  };
  const busy = async () => (await leave()).status === "busy";

  if (sw.op === "close") {
    if (await busy()) return answer(busyLine(old));
    // The close does not wait for leave's save, whose bound (90 s by default)
    // outlasts the action's. A save the flusher posts after the close lands on
    // this brief and leaves it closed: the close mark stays newer than the
    // brief's created_at, which a save keeps.
    const c = await deps.post(
      "session.brief_close",
      body({ brief_key: `work/${old}`, state: "closed" }),
      requestOpts(),
    );
    // A brief that is gone has nothing left to close.
    if (outcomeOf(c) === "ok" || (c.status === 404 && c.body?.detail?.code === "RESOURCE_NOT_FOUND")) {
      return answer(bind(null) ? closedLine(old) : WORK_UNREACHABLE);
    }
    return answer(closeFailed(c));
  }

  const { name } = sw;
  const key = `work/${name}`;
  if (sw.op === "new") {
    if (await busy()) return answer(busyLine(old));
    const created = {
      ...briefBody(scope, {
        key,
        sessionId: sid,
        branch: briefBranch(cwd),
        head: git(["rev-parse", "--verify", "HEAD"], cwd),
        trigger: "manual",
        events: [],
        cursor: "",
      }),
      // Create only: a brief already under the key refuses with 409.
      if_revision: 0,
      sections: {},
    };
    const res = await deps.post("session.brief_save", created, requestOpts());
    if (outcomeOf(res) === "ok") {
      if (!bind(name)) return answer(newFailedLine(name, "could not record it on this machine"));
      return answer(startedWorkLine(name, old));
    }
    if (res.status === 409) {
      const g = bodyOf(await deps.post("session.brief_get", body({ brief_key: key }), requestOpts()));
      if (!g?.found) return answer(newFailedLine(name, "it already exists"));
      const age = ageOf(g.updated_at, now);
      return answer(
        g.closed_at ? existsClosedLine(name, age) : existsLine(name, briefRepo(g), actorName(g.actor), age),
      );
    }
    return answer(outcomeOf(res) === "refused" ? newFailedLine(name, reasonOf(res)) : WORK_UNREACHABLE);
  }

  const got = await deps.post("session.brief_get", body({ brief_key: key, include_sections: true }), requestOpts());
  const g = bodyOf(got);
  if (!g) return answer(failedWork(got));
  if (!g.found) {
    const listed = await deps.post(
      "session.brief_list",
      body({ key_prefixes: ["work/"], limit: LIST_LIMIT }),
      requestOpts(),
    );
    // An older server ignores key_prefixes and lists every brief.
    const names = (bodyOf(listed)?.briefs ?? [])
      .map((b) => String(b?.brief_key ?? ""))
      .filter((k) => k.startsWith("work/"))
      .map((k) => k.slice(5));
    return answer(notFoundLine(name, closeNames(name, names, CLOSE_NAMES)));
  }
  const closed = Boolean(g.closed_at);
  const same = old === name;
  if (same && !closed) return answer(sameLine(name));
  // The line and the notice are built before any write, so nothing after the binding can throw.
  const moving = old && !same ? old : "";
  const person = closed
    ? reopenedLine(name, ageOf(g.closed_at, now), branchList(g), moving)
    : moving
      ? movingLine(moving, name)
      : continueLine(name, ageOf(g.updated_at, now), briefRepo(g), branchList(g));
  const id = `brief:${now}`;
  const text = briefNotice(g, { id, key, at: now });
  // Before the reopen, so a busy lease changes nothing.
  if (!same && (await busy())) return answer(busyLine(old));
  if (closed) {
    const c = await deps.post("session.brief_close", body({ brief_key: key, state: "open" }), requestOpts());
    if (outcomeOf(c) !== "ok") return answer(closeFailed(c));
  }
  if (!same && !bind(name)) return answer(WORK_UNREACHABLE);
  appendNotice(noticesPath(sid), { e: "brief", id, key, text, at: now });
  return answer(person);
}

/**
 * Run `switched.action` (applyPromptSwitch's) for the hook payload `payload`
 * within `budgetMs`; `deps` replaces some of DEPS (a test seam). Never throws.
 * A verbatim save's line with more lines after it ends with REST_HELD: its
 * prompt is not run.
 * @returns {Promise<ActionAnswer>}
 */
export async function runSwitchAction(
  switched,
  payload,
  { env = process.env, now = Date.now(), budgetMs = SWITCH_ACTION_MS, deps = {} } = {},
) {
  const { action } = switched;
  const { sw } = action;
  const opts = { view: switched.view, env, now, deadline: Date.now() + budgetMs, deps: { ...DEPS, ...deps } };
  try {
    if (action.kind === "work") return await workAction(action, payload, opts);
    if (sw.mode !== "verbatim") return await saveWindow(payload, opts);
    const a = await saveVerbatim(payload, sw, opts);
    return { ...a, person: a.person + (sw.rest ? REST_HELD : "") };
  } catch {
    return answer(actionFailedLine(sw));
  }
}
