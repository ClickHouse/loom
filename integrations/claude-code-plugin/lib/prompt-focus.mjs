// Optional compact pointers. A finished tool call may break a search tie.
// Only verified inline source in a completed turn can retire a
// location pointer. Neither case decides whether a tool may run.
import { createHash } from "node:crypto";
import fs from "node:fs";
import path from "node:path";
import { isErrorEvent } from "./after-tool.mjs";
import { isSource } from "./code-note.mjs";
import { gitBefore } from "./code-policy.mjs";
import { hookClient } from "./hook-client.mjs";
import {
  gitToplevel,
  pathUnder,
  planeEnabled,
  promptPointersMode,
  redactSecrets,
  resolveServerUrl,
  resolveToken,
  tokenId,
} from "./loom-client.mjs";
import { bareEdit, requestsRecheck } from "./prompt-pack.mjs";
import { CACHE_TTL_MS } from "./repo-due.mjs";
import { lastLookup, namesRemote, ownIndexed, remoteAt } from "./repo-scope.mjs";
import { callFiles } from "./session-paths.mjs";
import { noRecallNow } from "./session-switches.mjs";
import { commandText, normalizeToolName, parseBashBulk } from "./shell-command.mjs";
import { readSessionState, removeFile, sessionStatePath, writeSessionState } from "./tmp-state.mjs";
import { parseLines, readRange, readTail } from "./transcript.mjs";

const focusOn = () => process.env.LOOM_PROMPT_FOCUS === "on";
const overlapOn = () => process.env.LOOM_PROMPT_OVERLAP === "on";
const reuseOn = () => process.env.LOOM_PROMPT_REUSE === "on";
const KIND = "prompt-focus";
const LIMIT = 8;
const TTL = 10 * 60 * 1000;
const hash = (value) => createHash("sha256").update(JSON.stringify(value)).digest("hex");

function enabled(payload, view) {
  return (
    process.env.LOOM_PROMPT_PLAN === "compact" &&
    (focusOn() || overlapOn() || reuseOn()) &&
    planeEnabled("code") &&
    promptPointersMode() !== "off" &&
    typeof payload.session_id === "string" &&
    payload.session_id.trim() &&
    !payload.agent_id &&
    !payload.loom_no_recall &&
    !view.off &&
    !noRecallNow(payload, view, payload.hook_event_name)
  );
}

function clearFocus(sessionId) {
  if (sessionId) removeFile(sessionStatePath(KIND, sessionId));
}

// A cached match through a fork or another remote never admits a path,
// even where the person allows the prompt itself to go there.
function identity(root, repo, token, sessionId, deadline) {
  if (
    !root ||
    !token ||
    !ownIndexed(repo) ||
    !repo.org ||
    !repo.namespace ||
    // code.repos can supply asOf alone. Only index_status confirms the
    // path prefixes for that commit.
    !/^[a-f0-9]{40}$/.test(repo.asOf) ||
    repo.status?.git_head !== repo.asOf ||
    !Array.isArray(repo.prefixes) ||
    !(Date.now() - repo.ts < CACHE_TTL_MS)
  )
    return null;
  const origin = remoteAt(gitBefore(deadline, ["config", "--get", "remote.origin.url"], root) || "");
  if (!namesRemote(repo.repo, origin)) return null;
  const head = gitBefore(deadline, ["rev-parse", "HEAD"], root);
  if (!head) return null;
  return hash([
    sessionId,
    hookClient(),
    focusOn(),
    overlapOn(),
    reuseOn(),
    root,
    origin,
    head,
    resolveServerUrl(),
    // The token itself only when it has no jti, as in askedStatePath.
    tokenId(token) || token,
    repo.org,
    repo.namespace,
    repo.asOf,
  ]);
}

// Match only regular source files the indexed commit actually holds.
// Literal pathspecs keep a filename from selecting other entries.
function filesAt(root, repo, token, paths, deadline) {
  const files = paths.filter(
    (p) =>
      typeof p === "string" &&
      p.length <= 256 &&
      /^[\w-][\w.-]*(?:\/[\w-][\w.-]*)*$/.test(p) &&
      isSource(p, repo.prefixes) &&
      redactSecrets(p, token) === p,
  );
  if (!files.length) return new Map();
  const out = gitBefore(deadline, ["--literal-pathspecs", "ls-tree", "-z", repo.asOf, "--", ...files], root, true);
  const found = new Map();
  for (const row of (out || "").split("\0")) {
    const match = /^100(?:644|755) blob ([a-f0-9]{40})\t(.+)$/.exec(row);
    if (!match || !files.includes(match[2])) continue;
    const p = match[2];
    const file = path.join(root, p);
    if (pathUnder(root, file) !== p) continue;
    const stat = fs.lstatSync(file, { bigint: true, throwIfNoEntry: false });
    if (stat?.isFile())
      found.set(p, { blob: match[1], stamp: [stat.dev, stat.ino, stat.ctimeNs, stat.mtimeNs, stat.size].join("/") });
  }
  return found;
}

function recent(session, scope) {
  const state = readSessionState(KIND, session);
  if (state.scope !== scope || !Array.isArray(state.entries)) return [];
  const now = Date.now();
  return state.entries.slice(0, LIMIT).filter((e) => e?.at <= now && now - e.at < TTL);
}

function readReceipt(payload, at) {
  const id = payload.tool_use_id;
  const result = payload.tool_response;
  if (
    !payload.transcript_path ||
    typeof id !== "string" ||
    !id ||
    result.truncated ||
    result.isTruncated ||
    result.deferred
  )
    return;
  const call = hash([payload.transcript_path, id]);
  if (hookClient() === "codex" && (overlapOn() || reuseOn()) && normalizeToolName(payload.tool_name) === "Bash") {
    const command = commandText(payload.tool_input).trim();
    if (!/^(?:cat|sed)\s/.test(command) || /[\n\r]/.test(command)) return;
    const part = parseBashBulk(command);
    if (part?.kind !== "read") return;
    return { at, call, mode: "shell", first: part.offset ?? 1, count: part.limit ?? null };
  }
  const file = result.file;
  if (
    payload.tool_name !== "Read" ||
    !Number.isSafeInteger(file?.startLine) ||
    file.startLine < 1 ||
    !Number.isSafeInteger(file.numLines) ||
    file.numLines < 1 ||
    file.numLines > 2000
  )
    return;
  return { at, call, mode: "numbered", first: file.startLine, count: file.numLines };
}

// An unsuccessful Codex patch can return plain text. Only the success
// receipt names actual changes. Read those names a batch at a time.
function* fileBatches(payload, cwd) {
  if (payload.tool_name !== "apply_patch") {
    const files = callFiles({ ...payload, cwd });
    for (let i = 0; i < files.length; i += LIMIT) yield files.slice(i, i + LIMIT);
    return;
  }
  const receipt = payload.tool_response;
  if (typeof receipt !== "string" || !/^Success\. Updated the following files:\r?\n/.test(receipt)) return;
  const batch = [];
  for (const [, file] of receipt.matchAll(/^[AM] (.+)$/gm)) {
    batch.push(path.resolve(cwd, file));
    if (batch.length === LIMIT) yield batch.splice(0);
  }
  if (batch.length) yield batch;
}

// Runs in the foreground hook. A late detached recorder could put a file
// back after a compaction. Concurrent calls may lose a hint.
export function noteFocus(event, payload, view) {
  try {
    const session = payload.session_id;
    if (["SessionStart", "PreCompact", "SessionEnd"].includes(event)) return clearFocus(session);
    if (!["PostToolUse", "PostToolUseFailure"].includes(event) || !enabled(payload, view) || !payload.cwd) return;
    const result = payload.tool_response;
    const attemptedRead =
      payload.tool_name === "Read" ||
      (hookClient() === "codex" &&
        normalizeToolName(payload.tool_name) === "Bash" &&
        /^(?:cat|sed)\s/.test(commandText(payload.tool_input).trim()));
    const forget = () => {
      if (reuseOn() && attemptedRead) clearFocus(session);
    };
    if (payload.tool_name === "Read" && !result?.file) return forget();
    if (
      !result ||
      payload.error ||
      isErrorEvent(event, payload) ||
      result.success === false ||
      result.interrupted ||
      result.exit_code ||
      result.exitCode
    )
      return forget();
    const at = Date.now();
    const read = readReceipt(payload, at);
    if (!read) forget();
    if (!read && !focusOn()) return;
    const cwd = path.resolve(payload.cwd, payload.tool_input?.workdir || payload.tool_input?.cwd || ".");
    const deadline = Date.now() + 1500;
    const batches = fileBatches(payload, cwd);
    let files = batches.next().value;
    if (!files) return;
    const root = gitToplevel(payload.cwd, { timeoutMs: 1000 });
    const token = resolveToken();
    const repo = lastLookup(root);
    const scope = identity(root, repo, token, session, deadline);
    if (!scope) return;
    // A shell result with no status can also be an error. Only an
    // actual excerpt of this file shows it was read.
    const shell = normalizeToolName(payload.tool_name) === "Bash";
    const output = typeof result === "string" ? result : result.stdout || result.output;
    if (shell && (!output || typeof output !== "string")) return forget();

    const accepted = new Map();
    collect: for (; files && Date.now() < deadline; files = batches.next().value) {
      const paths = files.map((file) => pathUnder(root, file));
      const found = filesAt(root, repo, token, paths, deadline);
      for (const p of paths) {
        const file = found.get(p);
        if (!file || (shell && !containsLine(path.join(root, p), output))) continue;
        accepted.set(p, { path: p, stamp: file.stamp, at, read });
        if (accepted.size === LIMIT) break collect;
      }
    }
    if (!accepted.size) return forget();
    const previous = recent(session, scope);
    // Keep disjoint reads only while the file identity is unchanged.
    if (read && (overlapOn() || reuseOn())) {
      for (const old of previous) {
        const next = accepted.get(old.path);
        if (next?.stamp === old.stamp && old.read) {
          next.earlier = [old.read, ...(old.earlier || [])]
            .filter((r) => r.call !== read.call && at - r.at < TTL)
            .slice(0, 3);
        }
      }
    }
    const entries = [...accepted.values(), ...previous.filter((e) => !accepted.has(e.path))];
    writeSessionState(KIND, session, { scope, entries: entries.slice(0, LIMIT) });
  } catch {
    // Missing or changing files cost a hint, never a tool result.
  }
}

// Never read a pipe, a link or an unbounded file. Source stays in memory.
function smallSource(file) {
  const { O_RDONLY, O_NOFOLLOW, O_NONBLOCK } = fs.constants;
  const fd = fs.openSync(file, O_RDONLY | (O_NOFOLLOW ?? 0) | (O_NONBLOCK ?? 0));
  try {
    const st = fs.fstatSync(fd);
    if (!st.isFile() || st.size > 256 * 1024) return null;
    const buf = Buffer.alloc(st.size);
    return fs.readSync(fd, buf, 0, buf.length, 0) === buf.length ? buf : null;
  } finally {
    fs.closeSync(fd);
  }
}

function containsLine(file, output) {
  const lines = new Set(
    output
      .slice(0, 65536)
      .split(/\r?\n/)
      .filter((line) => line.trim().length >= 8),
  );
  return (
    lines.size &&
    smallSource(file)
      ?.toString("utf8")
      .split(/\r?\n/)
      .some((line) => lines.has(line))
  );
}

// Without explicit reuse, a bare edit requires the immediately preceding result.
function claudeResults(rows, session, latest, add) {
  // Some boundary records have no conversation ID or parent link.
  const main = [];
  for (const row of rows) {
    if (row?.isCompactSummary || ["compact_boundary", "context_reset", "permission_revoked"].includes(row?.subtype)) {
      main.length = 0;
    } else if (row?.sessionId === session && !row.isSidechain && row.uuid) main.push(row);
  }
  let reply = main.pop();
  // A Stop hook can leave its summary after the reply. It belongs to
  // that reply only when the parent link reaches it directly.
  if (reply?.type === "system" && reply.subtype === "stop_hook_summary") {
    if (
      reply.isApiErrorMessage ||
      reply.preventedContinuation ||
      reply.hookErrors?.length ||
      reply.failedHookErrorIndexes?.length ||
      reply.parentUuid !== main.at(-1)?.uuid
    )
      return;
    reply = main.pop();
  }
  if (reply?.type !== "assistant" || reply.isApiErrorMessage || reply.message?.stop_reason !== "end_turn") return;
  for (let row = main.pop(); row; row = main.pop()) {
    if (row.uuid !== reply.parentUuid || row.isApiErrorMessage || row.message?.stop_reason === "max_tokens") break;
    reply = row;
    if (row.type === "attachment") continue;
    if (row.type === "user" && Array.isArray(row.message?.content)) {
      for (const block of row.message.content) {
        if (
          block?.type === "tool_result" &&
          !block.is_error &&
          !block.truncated &&
          !block.isTruncated &&
          !block.deferred
        ) {
          add(block.tool_use_id, block.content);
        }
      }
    }
    if (latest) break;
  }
}

// A Codex tool event has no exit status. Require the inline result in
// a completed turn of this rollout, including a successful process exit.
function codexResults(rows, payload, add, proof) {
  const head = readRange(payload.transcript_path, 0, 64 * 1024).toString("utf8");
  const end = head.indexOf("\n");
  if (end < 0) return;
  const meta = parseLines(head.slice(0, end))[0];
  if (meta?.type !== "session_meta" || meta.payload?.id !== payload.session_id) return;
  let completed = null;
  const pending = [];
  for (const row of rows.reverse()) {
    const item = row?.payload;
    if (
      ["compacted", "session_meta"].includes(row?.type) ||
      ["context_compacted", "context_reset", "permission_revoked", "thread_rolled_back"].includes(item?.type)
    )
      break;
    if (row?.type === "event_msg") {
      if (item?.type === "task_complete") {
        if (completed && proof) return;
        completed = item;
      }
      if (item?.type === "turn_aborted" && proof) break;
      if (item?.type === "turn_aborted" || item?.type === "task_started") {
        // An older read used to skip a lookup needs both boundaries in the tail.
        if (proof && completed) {
          if (item.turn_id !== completed.turn_id) break;
          for (const [id, output] of pending) add(id, output);
        }
        pending.length = 0;
        completed = null;
      }
    }
    if (
      !completed ||
      row?.type !== "response_item" ||
      item?.type !== "function_call_output" ||
      item.truncated ||
      item.isTruncated ||
      item.deferred ||
      item.is_error ||
      typeof item.output !== "string"
    )
      continue;
    const match =
      /^(?:Chunk ID: [^\n]+\n)?(?:Wall time: [^\n]+\n)?Process exited with code 0\n(?:Original token count: \d+\n)?Output:\n([\s\S]*)$/.exec(
        item.output,
      );
    if (match) {
      if (proof) pending.push([item.call_id, match[1]]);
      else add(item.call_id, match[1]);
    }
  }
}

function inlineResults(payload, latest, proof) {
  const results = new Map();
  const add = (id, text) => {
    if (typeof id === "string" && id && typeof text === "string")
      results.set(hash([payload.transcript_path, id]), text);
  };
  const tail = readTail(payload.transcript_path, 128 * 1024);
  const rows = parseLines(tail.slice(0, tail.lastIndexOf("\n") + 1));
  // A cut or corrupt row might hide a reset. Ranking can tolerate uncertainty,
  // skipping the only automatic lookup cannot.
  if (proof && (!tail.endsWith("\n") || rows.length !== tail.split("\n").filter((s) => s.trim()).length))
    return results;
  if (hookClient() === "claude-code") claudeResults(rows, payload.session_id, latest, add);
  else if (!latest && hookClient() === "codex") codexResults(rows, payload, add, proof);
  return results;
}

function verifiedLines(read, content, source) {
  const first = read.first;
  const count = Math.min(read.count ?? source.length, source.length - first + 1);
  if (count <= 0 || count > 2000 || (read.mode === "numbered" && count !== read.count)) return 0;
  const lines = content.replace(/\r?\n$/, "").split(/\r?\n/);
  if (lines.length !== count) return 0;
  return lines.every((line, i) => {
    const n = first + i;
    if (read.mode === "shell") return line === source[n - 1];
    const numbered = /^ *(\d+)[→\t](.*)$/.exec(line);
    return numbered && Number(numbered[1]) === n && numbered[2] === source[n - 1];
  })
    ? count
    : 0;
}

// Neither the transcript nor source text goes in the session cache.
// Count each delivered line once, even for intersecting reads.
function delivered(payload, root, active, files, deadline, { latest = false, line = 0 } = {}) {
  const spans = new Map();
  if (!payload.transcript_path || !active.some((e) => e.read)) return spans;
  const results = inlineResults(payload, latest, line > 0);
  for (const entry of active) {
    if (Date.now() >= deadline) break;
    const receipts = [entry.read, ...(latest ? [] : entry.earlier || [])];
    // If the latest attempt at this line was cut, retry. A disjoint
    // newer read cannot invalidate verified evidence for this line.
    const eligible = line
      ? [receipts.find((r) => r && r.first <= line && (r.count == null || line < r.first + r.count))]
      : receipts;
    const reads = eligible.filter(
      (read) => read && results.has(read.call) && read.at <= Date.now() && Date.now() - read.at < TTL,
    );
    if (!reads.length) continue;
    const bytes = smallSource(path.join(root, entry.path));
    if (
      !bytes ||
      createHash("sha1")
        .update("blob " + bytes.length + "\0")
        .update(bytes)
        .digest("hex") !== files.get(entry.path).blob
    )
      continue;
    const source = new TextDecoder("utf-8", { fatal: true, ignoreBOM: true })
      .decode(bytes)
      .replace(/\r?\n$/, "")
      .split(/\r?\n/);
    const lines = new Set();
    for (const read of reads) {
      const count = verifiedLines(read, results.get(read.call), source);
      for (let i = 0; i < count; i++) lines.add(read.first + i);
    }
    if (lines.size) spans.set(entry.path, lines);
  }
  return spans;
}

/** Only the bare edit instruction is eligible. A request to read, check,
 *  explain or repeat a location still gets the lookup. */
export function promptFocus(payload, view, root, repo, lookup, token, deadline) {
  try {
    if (!lookup.compact || !enabled(payload, view)) return {};
    const search = lookup.op === "code.search";
    if (search && !focusOn() && !overlapOn()) return {};
    if (!search && !(lookup.op === "code.symbol" && bareEdit(payload.prompt))) return {};
    if (!search && !reuseOn() && (!focusOn() || hookClient() !== "claude-code")) return {};
    const scope = identity(root, repo, token, payload.session_id, deadline);
    if (!scope) return {};
    const entries = recent(payload.session_id, scope);
    const files = filesAt(
      root,
      repo,
      token,
      entries.map((e) => e.path),
      deadline,
    );
    const active = entries.filter((e) => files.get(e.path)?.stamp === e.stamp && e.stamp);
    if (search) {
      const out = focusOn() ? { paths: active.map((e) => e.path) } : {};
      if (overlapOn() && !view.everOff && !requestsRecheck(payload.prompt)) {
        const spans = delivered(payload, root, active, files, deadline);
        if (spans.size) out.overlap = { spans, commit: repo.asOf };
      }
      return out;
    }
    const [p, line] = lookup.name.split(":");
    const entry = active.find((e) => e.path === p);
    if (!entry?.read || view.everOff) return {};
    const lines = delivered(payload, root, [entry], files, deadline, { latest: !reuseOn(), line: Number(line) });
    return { visible: lines.get(p)?.has(Number(line)) };
  } catch {
    return {};
  }
}
