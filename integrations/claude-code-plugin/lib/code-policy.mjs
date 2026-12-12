// The code hook's policy: one judge for every client. An adapter
// (lib/adapters/<client>.mjs) turns the client's payload into a call and the
// verdict into the client's output; this module decides, with the pure rules
// of lib/code-shunt.mjs, and hands every decision to lib/shunt-ledger.mjs.
//
// A verdict is {action: "allow" | "deny" | "rewrite", events, scope}: `events`
// holds one event per read or search judged (none for a call that is neither),
// `text` the refusal of a deny, `input` the tool input a rewrite runs with.
// A deny carries the index's answer: the declarations of the lines a read
// asked for, or a symbol's definition.
//
// Fail-open: no token, no repository or an unindexed one, a lookup the index
// did not answer in full, a modified or untracked file, a targeted read, a
// shell command of several parts → the call runs.
// Bounds: the repository lookup (cached 10 min, 1 min when unanswered) has
// LOOM_SHUNT_RESOLVE_TIMEOUT_MS (8 s); a symbol or outline answer 2.5 s. None
// runs into the last LOOKUP_MARGIN_MS before the caller's deadline, and none
// starts with less than MIN_LOOKUP_MS to run.
//
// Side effects, all in $TMPDIR: the shared repository cache
// (lib/repo-scope.mjs), and per-session denial budgets for the read-window cap,
// symbol greps and tracker searches, and the whole files whose lookup gave no
// declarations (sessionStatePath "shunt-cap").

import fs from "node:fs";
import path from "node:path";
import { attributeHook, envSwitch, git, gitToplevel, pathUnder, planeEnabled, postBounded } from "./loom-client.mjs";
import {
  DEFAULT_MAX_LINES,
  DEFAULT_OUTLINE_BUDGET,
  DEFAULT_READ_CAP,
  SYMBOL_GREP_DENIALS_PER_SYMBOL,
  capBudgetSpent,
  classifyGrep,
  classifyRead,
  declarationsInSpan,
  denySymbolGrepWithAnswer,
  localFirstOn,
  localGrepText,
  readSpan,
  runLocalGrep,
  spendCapBudget,
  symbolInPattern,
  wholeSymbolAnswer,
} from "./code-shunt.mjs";
import { lookupDue, resolveIndexedRepo } from "./repo-scope.mjs";
import { isCompoundCommand } from "./shell-command.mjs";
import { SHUNT_CONSUMER, estimateTokensRead, estimateTokensSaved, recordDecisions } from "./shunt-ledger.mjs";
import { readSessionState, writeSessionState } from "./tmp-state.mjs";

export * from "./code-contract.mjs";

// One symbol or outline answer, asked only for a call the local rules would
// refuse. A call it does not answer runs having waited for it: once per symbol
// or whole file per session, at each over-cap read.
const LOOKUP_TIMEOUT_MS = 2500;
// No lookup runs into the last LOOKUP_MARGIN_MS before the deadline (room for
// the decision log's flush and the reply), and none starts with less than
// MIN_LOOKUP_MS to run: the call runs unanswered instead.
const LOOKUP_MARGIN_MS = 500;
const MIN_LOOKUP_MS = 200;
// The pass reason for a call whose budget spend could not be written: it passes.
const BUDGET_UNRECORDED = "budget_unrecorded";
// A shell command of several parts is never refused: a refusal withholds every
// part. Its reads and greps are still counted as passes.
const COMPOUND_COMMAND = { deny: null, reason: "compound_command" };
// The index did not answer in full, so there is nothing to refuse with.
const INDEX_UNANSWERED = { deny: null, reason: "index_unanswered" };
// The call runs: no event, nothing to log.
export const ALLOW = Object.freeze({ action: "allow", events: Object.freeze([]) });

/** Whether the code hook judges anything: the code plane runs, LOOM_CODE_SHUNT
 *  is not off, and the developer did not choose local-first, which stands the
 *  hook down entirely, whatever the commits. */
export function shuntOn() {
  return planeEnabled("code") && envSwitch("LOOM_CODE_SHUNT", true) && !localFirstOn();
}

/** The key of the call's per-session state. */
export function sessionKey(call) {
  return call.session_id || "nosession";
}

/** How long a request may take that must end LOOKUP_MARGIN_MS before
 *  `deadline` (epoch ms): `capMs`, cut to what is left; 0 when that is under
 *  MIN_LOOKUP_MS, and the request is not made. */
export function timeLeft(deadline, capMs) {
  const left = deadline - Date.now() - LOOKUP_MARGIN_MS;
  return left >= MIN_LOOKUP_MS ? Math.min(capMs, left) : 0;
}

// One repository lookup per call: the tracker shunt and the code rules both ask.
const checkouts = new WeakMap();

/** The indexed repository of the call's checkout, with its `root`; null
 *  outside a checkout or in one no index holds. Every request this process
 *  makes from here on names the call's session, prompt and tool call. */
export function indexedCheckout(call) {
  if (!checkouts.has(call)) checkouts.set(call, lookUpCheckout(call));
  return checkouts.get(call);
}

async function lookUpCheckout(call) {
  attributeHook({
    session_id: call.session_id,
    prompt_id: call.prompt_id,
    tool_use_id: call.tool_use_id,
    hook_event_name: "PreToolUse",
  });
  const root = gitToplevel(call.cwd);
  if (!root) return null;
  const repo = await resolveIndexedRepo(root);
  return repo.indexed ? { ...repo, root } : null;
}

/** Per-session counts, {key: n}: three denial budgets, over-cap reads (the
 *  file's path), symbol greps (`sym:`) and answered tracker searches (`qa:`),
 *  and the whole files whose lookup gave no declarations (`miss:`), asked
 *  about once.
 *  {} when the file is missing or refused. A denial is given only when its
 *  spend was written: when the file cannot be kept (tmp not writable, or a file
 *  planted there) the call passes as if its budget were spent, so a planted
 *  file cannot lock the agent out. */
export function readCapCounts(sessionId) {
  return readSessionState("shunt-cap", sessionId);
}

/** True when the spend was kept. */
export function writeCapCounts(sessionId, counts) {
  return writeSessionState("shunt-cap", sessionId, counts);
}

/**
 * The verdict on one call. `ctx.deadline` is the epoch ms by which the client
 * must have its reply; `ctx.segments` the read and search segments of a shell
 * command (parseBashBulkSegments), which the caller has already parsed.
 */
export async function judge(call, ctx) {
  if (!shuntOn()) return ALLOW;
  const shell = call.kind === "shell";
  const bulks = shell && envSwitch("LOOM_SHUNT_BASH", true) ? ctx.segments : [];
  // A shell command with no read or search in it has nothing to judge: it
  // costs no git call while the checkout's shared entry is fresh. One that has
  // lapsed is renewed here, as by any other call: where this hook runs before
  // every shell command, the file context then finds it fresh and waits for no
  // lookup of its own.
  if (shell && !bulks.length && !lookupDue(call.cwd)) return ALLOW;
  if (call.kind === "grep" && !envSwitch("LOOM_SHUNT_GREP", true)) return ALLOW;
  const repo = await indexedCheckout(call);
  // No freshness stand-down: neither commit distance nor an overdue mirror
  // fetch turns the hook off; `asOf` rides the refusal as information.
  if (!repo) return ALLOW;
  const job = {
    repo,
    sessionId: sessionKey(call),
    deadline: ctx.deadline,
    maxLines: Number(process.env.LOOM_SHUNT_MAX_LINES || DEFAULT_MAX_LINES),
    readCap: Math.max(0, Number(process.env.LOOM_SHUNT_READ_CAP || DEFAULT_READ_CAP) || 0),
    // The refusal names this checkout's org/namespace.
    base: { prefixes: repo.prefixes, asOf: repo.asOf, org: repo.org || "", namespace: repo.namespace || "" },
  };
  let items;
  if (call.kind === "read") items = [await readItem(job, call)];
  else if (call.kind === "grep") items = [await grepItem(job, call)];
  else items = await shellItems(job, call, bulks);
  items = items.filter(Boolean);
  const events = items.map((item) => item.event);
  const scope = { org: job.base.org, namespace: job.base.namespace };
  // Only a call that is one read or one search is refused, so at most one item answers.
  const answer = items.find((item) => item.text);
  const rewrite = items.find((item) => item.input);
  await recordDecisions(scope, job.sessionId, events, answer?.text);
  if (answer) return { action: "deny", text: answer.text, events, scope };
  if (rewrite) return { action: "rewrite", input: rewrite.input, events, scope };
  return { action: "allow", events, scope };
}

/** One judged read or search: its event, and the refusal text of an answer. */
function decided(tool, verdict, { tokens, path: rel = "", span = { start: 0, end: 0 } }) {
  const event = {
    decision: verdict.deny ? "answered" : "ran_locally",
    reason: verdict.deny ? "" : verdict.reason,
    tool,
    path: rel,
    start_line: span.start,
    end_line: span.end,
    tokens,
  };
  return verdict.deny ? { event, text: verdict.deny } : { event };
}

function countLines(abs) {
  try {
    const st = fs.statSync(abs);
    if (!st.isFile()) return 0;
    if (st.size > 4 * 1024 * 1024) return Number.MAX_SAFE_INTEGER; // huge: certainly bulk
    const buf = fs.readFileSync(abs);
    let n = 0;
    for (let i = 0; i < buf.length; i++) if (buf[i] === 10) n++;
    return n + (buf.length && buf[buf.length - 1] !== 10 ? 1 : 0);
  } catch {
    return 0;
  }
}

function fileBytes(abs) {
  try {
    const st = fs.statSync(abs);
    return st.isFile() ? st.size : 0;
  } catch {
    return 0;
  }
}

/** "" when the file matches HEAD, "untracked" when git does not know it,
 *  "modified" otherwise — either way the index cannot describe it, but the
 *  two are different addressable volumes for a working-tree overlay. */
function gitStatusClass(root, rel) {
  const status = git(["status", "--porcelain", "--", rel], root);
  if (status === "") return "";
  return status.startsWith("??") ? "untracked" : "modified";
}

/** The bound of one answer lookup. */
function lookupMs(job) {
  return timeLeft(job.deadline, LOOKUP_TIMEOUT_MS);
}

/** The index's declarations in `span` of `rel`: one bounded code.outline. []
 *  when it did not answer for the whole span. */
async function indexedDeclarations(job, rel, span, timeoutMs) {
  const { repo } = job;
  if (!repo.namespace) return [];
  const outline = await postBounded(
    "code.outline",
    {
      org: repo.org || "",
      namespace: repo.namespace,
      path: rel,
      token_budget: DEFAULT_OUTLINE_BUDGET,
      include_lessons: false,
      consumer: SHUNT_CONSUMER,
    },
    { timeoutMs },
  );
  return declarationsInSpan(outline, span);
}

/** The declarations a refusal of this read would list, [] when the index does
 *  not hold them all. A whole file (`missKey` set) is asked about once per
 *  session: a lookup that gave none, whether the index answered with an empty
 *  or cut outline or did not answer, is kept in the counts file under that
 *  key, so an unreachable server costs each file one wait. A lookup the
 *  deadline leaves no time for is not made and not kept. The counts are read
 *  again for the write: another hook of the session may have spent a budget
 *  during the lookup. */
async function readDeclarations(job, rel, span, missKey) {
  if (missKey && capBudgetSpent(readCapCounts(job.sessionId), missKey, 1)) return [];
  const timeoutMs = lookupMs(job);
  if (!timeoutMs) return [];
  const declarations = await indexedDeclarations(job, rel, span, timeoutMs);
  if (missKey && !declarations.length) {
    writeCapCounts(job.sessionId, spendCapBudget(readCapCounts(job.sessionId), missKey));
  }
  return declarations;
}

/** The item (event and refusal text) for a read-shaped call (Read tool or
 *  `cat`): classify, price, span. A ranged read consults the session's cap
 *  budget first; a cap denial spends one of the file's denials. A denial
 *  carries the declarations of the lines asked for; without them, or inside a
 *  `compound` command, the read passes. `fromEnd`: the slice is the file's
 *  last `limit` lines (`tail -n N`). */
async function readShapedItem(job, opts) {
  const { tool, rel, abs, limit, fromEnd, denyRewrite, compound } = opts;
  const lineCount = countLines(abs);
  const offset = fromEnd ? Math.max(1, lineCount - limit + 1) : opts.offset;
  const bytes = fileBytes(abs);
  const ranged = offset != null || limit != null;
  const capCounts = job.readCap > 0 && ranged ? readCapCounts(job.sessionId) : {};
  const readCtx = {
    ...job.base,
    rel,
    offset,
    limit,
    lineCount,
    modified: gitStatusClass(job.repo.root, rel),
    readCap: job.readCap,
    capCounts,
  };
  const span = readSpan({ lineCount, offset, limit });
  let verdict = classifyRead(readCtx, job.maxLines);
  if (verdict.deny && compound) verdict = COMPOUND_COMMAND;
  else if (verdict.deny) {
    const asked = ranged ? span : { start: 1, end: lineCount };
    const declarations = await readDeclarations(job, rel, asked, ranged ? "" : `miss:${rel}`);
    verdict = declarations.length ? classifyRead({ ...readCtx, declarations }, job.maxLines) : INDEX_UNANSWERED;
  }
  if (verdict.capped && !writeCapCounts(job.sessionId, spendCapBudget(readCapCounts(job.sessionId), rel)))
    verdict = { deny: null, reason: BUDGET_UNRECORDED };
  if (verdict.deny && denyRewrite) verdict.deny = denyRewrite(verdict.deny);
  // What the read lets into the context: the whole file, or the span of a
  // ranged read. A hit kept that out, less the refusal's own text.
  const read = estimateTokensRead({ bytes, lineCount, offset, limit });
  const tokens = verdict.deny ? Math.max(0, read - estimateTokensSaved(verdict.deny.length)) : read;
  return decided(tool, verdict, { tokens, path: rel, span });
}

/** classifyGrep with the symbol rule's once-per-symbol budget:
 *  the budget shares the read-cap counts file under a `sym:` key. A grep that
 *  would be a symbol lookup spends nothing when it passes: as one part of a
 *  `compound` command, or as one whose lookup the deadline leaves no time for. */
function classifySymbolGrep(job, ctx, compound = false) {
  const symbol = ctx.isFile ? symbolInPattern(ctx.pattern) : "";
  if (!symbol) return classifyGrep(ctx);
  const key = `sym:${symbol}`;
  const counts = readCapCounts(job.sessionId);
  const verdict = classifyGrep({
    ...ctx,
    symbol,
    symbolBudgetSpent: capBudgetSpent(counts, key, SYMBOL_GREP_DENIALS_PER_SYMBOL),
  });
  if (verdict.symbol && compound) return COMPOUND_COMMAND;
  if (verdict.symbol && !lookupMs(job)) return INDEX_UNANSWERED;
  if (verdict.symbol && !writeCapCounts(job.sessionId, spendCapBudget(counts, key)))
    return { deny: null, reason: BUDGET_UNRECORDED };
  return verdict;
}

/** A symbol-grep denial carries the definition: one bounded code.symbol call,
 *  so the turn is one model round, not three (denied grep, loom_code_symbol,
 *  confirming grep). The index answer is the answer, whatever commit the
 *  checkout is on; named files the caller modified get their local grep
 *  inlined. When the index holds no single definition, does not answer in
 *  time, or those lines do not fit, the grep runs. */
async function answerSymbolDeny(job, verdict, ctx, { cwd, files }) {
  if (!verdict.symbol) return verdict;
  const { repo } = job;
  const timeoutMs = lookupMs(job);
  if (!repo.namespace || !timeoutMs) return INDEX_UNANSWERED;
  const res = await postBounded(
    "code.symbol",
    {
      org: repo.org || "",
      namespace: repo.namespace,
      name: verdict.symbol,
      include_body: false,
      include_history: false,
      include_examples: false,
      include_lessons: false,
      lead: false,
    },
    { timeoutMs },
  );
  const dirtyFiles = files.filter((f) => {
    const rel = pathUnder(repo.root, path.resolve(cwd, f));
    return rel != null && gitStatusClass(repo.root, rel) !== "";
  });
  const localGrep = dirtyFiles.length
    ? localGrepText(runLocalGrep(cwd, ctx.pattern, dirtyFiles), { pattern: ctx.pattern, files: dirtyFiles })
    : "";
  const answer = wholeSymbolAnswer(res, { asOf: repo.asOf, namespace: repo.namespace, localGrep, dirtyFiles });
  if (!answer) return INDEX_UNANSWERED;
  return { ...verdict, deny: denySymbolGrepWithAnswer({ ...ctx, symbol: verdict.symbol }, answer) };
}

/** The Read tool. A path outside the checkout is not judged. */
async function readItem(job, call) {
  const abs = path.resolve(call.cwd, call.read.path);
  const rel = pathUnder(job.repo.root, abs);
  if (rel == null) return null;
  return readShapedItem(job, { tool: call.tool, rel, abs, offset: call.read.offset, limit: call.read.limit });
}

/** The Grep tool. A missing search root is not judged: the grep fails itself. */
async function grepItem(job, call) {
  const { grep } = call;
  const root = job.repo.root;
  const abs = path.resolve(call.cwd, String(grep.path || "."));
  const rel = pathUnder(root, abs);
  let isFile = false;
  try {
    isFile = fs.statSync(abs).isFile();
  } catch {
    return null;
  }
  // Claude Code's Grep lists matching files unless asked for the lines. A
  // one-file grep that asks for line numbers or context wants the lines:
  // as a file list it answers with the file's own name and costs a turn.
  if (isFile && rel != null && grep.wants_lines) {
    const item = decided(call.tool, { deny: null, reason: "file_grep_lines" }, { tokens: 0, path: rel });
    return { ...item, input: { ...grep.input, output_mode: "content" } };
  }
  const ctx = {
    ...job.base,
    rel,
    isFile,
    pattern: grep.pattern,
    outputMode: String(grep.output_mode || "files_with_matches"),
    modified: isFile && rel != null ? gitStatusClass(root, rel) : "",
  };
  const verdict = await answerSymbolDeny(job, classifySymbolGrep(job, ctx), ctx, {
    cwd: call.cwd,
    files: isFile ? [String(grep.path)] : [],
  });
  // Grep output size is unknowable up front: tokens 0 either way.
  return decided(call.tool, verdict, { tokens: 0, path: rel || "" });
}

/** Each read or search segment of a `;` / `&&` / `|` chain, in order; only a
 *  command that is one read or one grep can be refused. */
async function shellItems(job, call, bulks) {
  const compound = isCompoundCommand(call.shell.command);
  const items = [];
  for (const bulk of bulks) {
    items.push(await bulkItem(job, { bulk, cwd: path.resolve(call.shell.cwd, bulk.cwd || "."), compound }));
  }
  return items;
}

/** One read- or search-shaped shell segment. Inside a `compound` command it
 *  passes: no lookup is made and no denial budget is spent. */
async function bulkItem(job, { bulk, cwd, compound }) {
  const root = job.repo.root;
  if (bulk.kind === "read") {
    const abs = path.resolve(cwd, bulk.file);
    const rel = pathUnder(root, abs);
    if (rel == null) return null;
    // A `sed -n 'A,Bp'` / `head -n N` / `tail -n +A` /
    // `awk 'NR>=A && NR<=B'` slice carries its span, so the read-window
    // cap judges it exactly as Read(offset, limit); `tail -n N` carries a
    // length alone, counted back from the file's last line; a whole-file
    // `cat`, `nl`, `tac`, `sed -n p` keeps the whole-file rule.
    const cmdName = bulk.cmd || "cat";
    return readShapedItem(job, {
      tool: `Bash:${cmdName}`,
      rel,
      abs,
      compound,
      offset: bulk.offset,
      limit: bulk.limit,
      fromEnd: bulk.offset == null && bulk.limit != null,
      denyRewrite: (t) => t.replace(/^loom-code-shunt: Read of /, `loom-code-shunt: \`${cmdName}\` of `),
    });
  }
  const abs = path.resolve(cwd, bulk.dir);
  const rel = pathUnder(root, abs);
  let isFile = false;
  try {
    isFile = fs.statSync(abs).isFile();
  } catch {
    return null;
  }
  const ctx = {
    ...job.base,
    rel,
    isFile,
    pattern: bulk.pattern,
    modified: isFile && rel != null ? gitStatusClass(root, rel) : "",
  };
  const verdict = await answerSymbolDeny(job, classifySymbolGrep(job, ctx, compound), ctx, {
    cwd,
    files: bulk.files || [bulk.dir],
  });
  return decided("Bash:grep", verdict, { tokens: 0, path: rel || "" });
}
