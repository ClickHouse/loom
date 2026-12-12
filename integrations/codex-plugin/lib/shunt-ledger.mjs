// Decision accounting for the code hook. lib/code-policy.mjs hands every
// verdict's events to recordDecisions, whatever the client.
//
// Every decision for a bulk-read-shaped call inside an indexed repository,
// hit (answered) or pass (ran locally), is one TSV line in the user's
// decision log and in the session's unflushed batch. Batches flush to Loom as
// code.outcome rows (shunt_hit, and one shunt_pass per pass reason), so tokens
// kept out and let in are a production series.
//
// Side effects, all in $TMPDIR through lib/tmp-state.mjs's private-file
// helpers: the user's decision log (tmpStatePath "shunt-log") and one batch per
// reporting scope and session (named by batchKind), flushed as code.outcome
// rows (300 ms) on a deny or every SHUNT_FLUSH_EVERY lines.

import { createHash, randomBytes } from "node:crypto";
import fs from "node:fs";
import path from "node:path";

import { RAN_LOCALLY_REASONS } from "./code-contract.mjs";
import { readSpan } from "./code-shunt.mjs";
import { envSwitch, postBoundedResult, resolveServerUrl, resolveToken } from "./loom-client.mjs";
import { readPrivateFile, removeFile, sessionStatePath, tmpStatePath, writePrivateFile } from "./tmp-state.mjs";

export const SHUNT_FLUSH_EVERY = 50;
/** `source` of a hit row and of a pass line with no known pass reason. */
export const SHUNT_CLIENT_SOURCE = "claude-code-shunt";
/** `consumer` of every request the code hook sends. */
export const SHUNT_CONSUMER = "claude-code-shunt";

/** The tmp-state kind every pending batch of one reporting scope shares: the
 *  server, the token (hashed) and the repository's org/namespace, so a flush
 *  posts only batches it would have posted itself. */
export function batchKind({ serverUrl = "", token = "", org = "", namespace = "" } = {}) {
  const tokenId = createHash("sha256").update(String(token)).digest("hex").slice(0, 16);
  const scope = createHash("sha256").update(`${serverUrl}|${tokenId}|${org}/${namespace}`).digest("hex").slice(0, 12);
  return `shunt-pending-${scope}`;
}

/** Tokens the model did not ingest because a hit denied the read: bytes/4
 *  (the same estimate bench/code_shunt_tokens.py uses). 0 when unknown
 *  (a tree-wide grep's output size is not knowable before it runs). */
export function estimateTokensSaved(bytes) {
  const n = Number(bytes);
  return Number.isFinite(n) && n > 0 ? Math.floor(n / 4) : 0;
}

/** Tokens a PASSED Read puts into the model's context: the file's bytes/4
 *  scaled to the share of lines the span covers (bytes/4 is within 3.4% for
 *  served JSON; here it is the raw file, the same figure estimateTokensSaved
 *  uses for a hit, so hit and pass tokens add up). This is what the shunt
 *  report sums per pass reason. */
export function estimateTokensRead({ bytes, lineCount, offset, limit }) {
  const b = Number(bytes);
  if (!Number.isFinite(b) || b <= 0) return 0;
  if (offset == null && limit == null) return estimateTokensSaved(b);
  const { start, end } = readSpan({ lineCount, offset, limit });
  if (!start) return 0;
  return Math.floor((b * (end - start + 1)) / Number(lineCount) / 4);
}

/** Field sanitiser for the TSV log: one line, no tabs, bounded. */
function cell(v, max) {
  return String(v ?? "")
    .replace(/[\t\r\n]+/g, " ")
    .slice(0, max);
}

/** One log line: ISO ts, decision, tool, tokens, reason head, pass reason,
 *  path, start line, end line — tab-separated, no tabs inside a cell. */
export function formatShuntLine({
  decision,
  tool,
  tokensSaved = 0,
  reason = "",
  ts,
  passReason = "",
  path = "",
  startLine = 0,
  endLine = 0,
}) {
  const d = decision === "hit" ? "hit" : "pass";
  const head = cell(String(reason || "").split(" — ")[0], 200);
  const pr = d === "pass" && RAN_LOCALLY_REASONS.includes(passReason) ? passReason : "";
  const cells = [
    ts || new Date().toISOString(),
    d,
    cell(tool || "?", 32),
    Math.max(0, Math.floor(Number(tokensSaved) || 0)),
    head,
    pr,
    cell(path, 240),
    Math.max(0, Math.floor(Number(startLine) || 0)),
    Math.max(0, Math.floor(Number(endLine) || 0)),
  ];
  return cells.join("\t") + "\n";
}

/** `path:start-end` for a decision's span, `path` alone when the lines are
 *  unknown, "" when nothing is known — the shape CodeOutcomeInput.spans takes. */
export function spanString(path, startLine, endLine) {
  const p = String(path || "");
  const a = Math.floor(Number(startLine) || 0);
  const b = Math.floor(Number(endLine) || 0);
  if (a > 0 && b >= a) return p ? `${p}:${a}-${b}` : `${a}-${b}`;
  return p;
}

/** Fold pending log text into code.outcome payloads: ONE shunt_hit body
 *  (source = the client) and one shunt_pass body PER PASS REASON (source =
 *  the reason), each with `targets` (one tool name per decision) and
 *  `spans` aligned with it (`path:start-end`, "" unknown); tokens summed.
 *  A pass line with no known reason folds under the client source.
 *  Malformed lines (not nine cells) are skipped, never thrown on. `passes` is ordered by
 *  reason so a batch flushes deterministically. */
export function aggregateShuntLog(text) {
  const mk = () => ({ count: 0, tokens: 0, tools: [], spans: [] });
  const hit = mk();
  const passes = new Map();
  for (const line of String(text || "").split("\n")) {
    if (!line) continue;
    const cells = line.split("\t");
    if (cells.length !== 9) continue;
    const [, decision, tool, tokens, , passReason, path, start, end] = cells;
    let side;
    if (decision === "hit") side = hit;
    else if (decision === "pass") {
      const key = RAN_LOCALLY_REASONS.includes(passReason) ? passReason : SHUNT_CLIENT_SOURCE;
      side = passes.get(key) || passes.set(key, mk()).get(key);
    } else continue;
    side.count += 1;
    side.tokens += Math.max(0, Number(tokens) || 0);
    if (side.tools.length < 50) {
      side.tools.push(tool || "?");
      side.spans.push(spanString(path, start, end));
    }
  }
  const body = (side, action, source) =>
    side.count
      ? { action, trace_run_id: "", targets: side.tools, spans: side.spans, tokens_saved: side.tokens, source }
      : null;
  const passBodies = [...passes.keys()].sort().map((k) => body(passes.get(k), "shunt_pass", k));
  const lines = hit.count + [...passes.values()].reduce((n, side) => n + side.count, 0);
  return { hit: body(hit, "shunt_hit", SHUNT_CLIENT_SOURCE), passes: passBodies, lines };
}

/** Flush policy: a deny already paid a server round trip, so piggy-back on
 *  it; otherwise only once the backlog is worth a request. Pass-throughs
 *  therefore never add network latency by themselves. */
export function shouldFlushShunt({ denied, pending }) {
  return Boolean(denied) || pending >= SHUNT_FLUSH_EVERY;
}

// --- the log and its flush ---------------------------------------------------

const FLUSH_TIMEOUT_MS = 300;
const UID = typeof process.getuid === "function" ? process.getuid() : "";

/** The unflushed batch of `scope` ({org, namespace}) for this session: `kind`
 *  names the reporting scope (server, token, repository) every batch of it
 *  shares, `path` this session's batch, a name nobody can create ahead of the
 *  session. Batches and claimed batches are swept with the other state files.
 *  A flush also claims the scope's other batches: those ended or crashed
 *  sessions left, and those of sessions still running. */
function pendingFor(scope, sessionId) {
  const kind = batchKind({
    serverUrl: resolveServerUrl(),
    token: resolveToken(),
    org: scope.org || "",
    namespace: scope.namespace || "",
  });
  return { kind, path: sessionStatePath(kind, sessionId, { ext: ".log" }) };
}

/** Append one decision line to the user's log (one per user) and to the
 *  batch; returns the number of unflushed lines. Sync appends of one short
 *  line: microseconds, and never on the network. */
function logDecision(pending, line) {
  try {
    writePrivateFile(tmpStatePath("shunt-log", UID, { ext: ".log" }), line, { append: true });
  } catch {
    /* tmp not writable, or a file we do not own: fine */
  }
  try {
    writePrivateFile(pending.path, line, { append: true });
    return readPrivateFile(pending.path).split("\n").length - 1;
  } catch {
    return 0;
  }
}

/** The batch files of this reporting scope that this user owns: this
 *  session's and any other session's. Another user's file, a link or a hard
 *  link is left alone. */
function scopeBatches(pending) {
  const dir = path.dirname(pending.path);
  const prefix = `loom-${pending.kind}-`;
  let names = [];
  try {
    names = fs.readdirSync(dir);
  } catch {
    return [];
  }
  return names
    .filter((n) => n.startsWith(prefix) && n.endsWith(".log"))
    .map((n) => path.join(dir, n))
    .filter((file) => {
      try {
        const st = fs.lstatSync(file);
        return st.isFile() && st.nlink === 1 && (UID === "" || st.uid === UID);
      } catch {
        return false;
      }
    });
}

/** Claim one batch by renaming it to a name of this process, read it with the
 *  private-file checks, and remove it: of two hooks flushing at once only one
 *  gets each batch. "" when another hook claimed it first, or it is not ours. */
function claimBatch(file) {
  const claimed = tmpStatePath("shunt-claim", `${file}:${process.pid}:${randomBytes(8).toString("hex")}`, {
    ext: ".log",
  });
  try {
    fs.renameSync(file, claimed);
  } catch {
    return "";
  }
  let text = "";
  try {
    text = readPrivateFile(claimed);
  } catch {
    /* replaced between the check and the rename: not ours to post */
  }
  removeFile(claimed);
  return text;
}

/** Ship the scope's pending batches as code.outcome rows, each request bounded
 *  by FLUSH_TIMEOUT_MS; a lost batch costs a few counter ticks. Each batch is
 *  claimed before it is read, so it is posted at most once. Settles when the
 *  requests do: the hook exits as soon as it has replied. */
async function flushPending(scope, pending) {
  const text = scopeBatches(pending).map(claimBatch).join("");
  if (!text) return;
  const agg = aggregateShuntLog(text);
  const opts = { timeoutMs: FLUSH_TIMEOUT_MS };
  const fields = { org: scope.org || "", namespace: scope.namespace || "", consumer: SHUNT_CONSUMER };
  const bodies = [agg.hit, ...agg.passes].filter(Boolean);
  await Promise.all(bodies.map((body) => postBoundedResult("code.outcome", { ...fields, ...body }, opts)));
}

/**
 * Log a verdict's `events` (lib/code-policy.mjs) for `scope` ({org,
 * namespace}) and session `sessionId`, and flush the scope's batches when one
 * was answered or the batch is due. `denyText` is the refusal of the answered
 * event, whose head the log line keeps. LOOM_SHUNT_LOG=off writes no line,
 * LOOM_SHUNT_REPORT=off posts nothing. Never throws.
 */
export async function recordDecisions(scope, sessionId, events, denyText = "") {
  if (!events.length) return;
  try {
    const pending = pendingFor(scope, sessionId);
    const denied = events.some((e) => e.decision === "answered");
    let unflushed = 0;
    if (envSwitch("LOOM_SHUNT_LOG", true)) {
      for (const e of events) {
        const hit = e.decision === "answered";
        const line = formatShuntLine({
          decision: hit ? "hit" : "pass",
          tool: e.tool,
          tokensSaved: e.tokens,
          reason: hit ? denyText : "",
          passReason: hit ? "" : e.reason,
          path: e.path,
          startLine: e.start_line,
          endLine: e.end_line,
        });
        unflushed = logDecision(pending, line);
      }
    }
    if (envSwitch("LOOM_SHUNT_REPORT", true) && shouldFlushShunt({ denied, pending: unflushed })) {
      await flushPending(scope, pending);
    }
  } catch {
    /* an unresolvable server or token, or a lost batch: a few counter ticks, never the verdict */
  }
}
