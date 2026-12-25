// Optional compact pointers. A finished tool call may break a search tie.
// Only an inline Read result followed by an assistant turn can retire a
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
} from "./loom-client.mjs";
import { CACHE_TTL_MS } from "./repo-due.mjs";
import { lastLookup, namesRemote, ownIndexed, remoteAt } from "./repo-scope.mjs";
import { callFiles } from "./session-paths.mjs";
import { noRecallNow } from "./session-switches.mjs";
import { normalizeToolName } from "./shell-command.mjs";
import { readSessionState, removeFile, sessionStatePath, writeSessionState } from "./tmp-state.mjs";
import { parseLines, readTail } from "./transcript.mjs";

const KIND = "prompt-focus";
const LIMIT = 8;
const TTL = 10 * 60 * 1000;
const hash = (value) => createHash("sha256").update(JSON.stringify(value)).digest("hex");

function enabled(payload, view) {
  return (
    process.env.LOOM_PROMPT_PLAN === "compact" &&
    process.env.LOOM_PROMPT_FOCUS === "on" &&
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
    root,
    origin,
    head,
    resolveServerUrl(),
    token,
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

function readReceipt(payload) {
  const file = payload.tool_response?.file;
  if (
    payload.tool_name !== "Read" ||
    !payload.transcript_path ||
    typeof payload.tool_use_id !== "string" ||
    !payload.tool_use_id ||
    !Number.isSafeInteger(file?.startLine) ||
    file.startLine < 1 ||
    !Number.isSafeInteger(file.numLines) ||
    file.numLines < 1 ||
    file.numLines > 2000 ||
    payload.tool_response.truncated ||
    payload.tool_response.isTruncated
  )
    return undefined;
  return { call: hash([payload.transcript_path, payload.tool_use_id]), first: file.startLine, count: file.numLines };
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
    if (event !== "PostToolUse" || !enabled(payload, view) || !payload.cwd) return;
    const result = payload.tool_response;
    if (payload.tool_name === "Read" && !result?.file) return;
    if (
      !result ||
      payload.error ||
      isErrorEvent(event, payload) ||
      result.success === false ||
      result.interrupted ||
      result.exit_code ||
      result.exitCode
    )
      return;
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
    const read = readReceipt(payload);
    const at = Date.now();
    // A shell result with no status can also be an error. Only an
    // actual excerpt of this file shows it was read.
    const shell = normalizeToolName(payload.tool_name) === "Bash";
    const output = typeof result === "string" ? result : result.stdout || result.output;
    if (shell && (!output || typeof output !== "string")) return;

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
    if (!accepted.size) return;
    const entries = [...accepted.values(), ...recent(session, scope).filter((e) => !accepted.has(e.path))];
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

function delivered(payload, read, file, blob) {
  if (!read || !payload.transcript_path || hookClient() !== "claude-code") return false;
  const tail = readTail(payload.transcript_path, 128 * 1024);
  const rows = parseLines(tail.slice(0, tail.lastIndexOf("\n") + 1));
  // The client can attach a prompt snapshot between the Read and the
  // reply. Follow only that conversation branch, never a prior answer.
  const main = rows.filter((r) => r?.sessionId === payload.session_id && !r.isSidechain && r.uuid);
  let reply = main.pop();
  if (reply?.type !== "assistant" || reply.isApiErrorMessage || reply.message?.stop_reason !== "end_turn") return false;
  let result = main.pop();
  while (result?.type === "attachment" && reply.parentUuid === result.uuid) {
    reply = result;
    result = main.pop();
  }
  if (result?.type !== "user" || reply.parentUuid !== result.uuid) return false;
  const blocks = result.message?.content;
  const block =
    Array.isArray(blocks) &&
    blocks.find((b) => b?.type === "tool_result" && hash([payload.transcript_path, b.tool_use_id]) === read.call);
  if (!block || block.is_error || block.truncated || block.deferred || typeof block.content !== "string") return false;
  const lines = block.content.replace(/\n$/, "").split("\n");
  if (lines.length !== read.count) return false;
  const bytes = smallSource(file);
  if (!bytes || createHash("sha1").update(`blob ${bytes.length}\0`).update(bytes).digest("hex") !== blob) return false;
  const source = bytes.toString("utf8").split(/\r?\n/);
  return lines.every((line, i) => {
    const numbered = /^ *(\d+)[→\t](.*)$/.exec(line);
    const n = read.first + i;
    return numbered && Number(numbered[1]) === n && numbered[2] === source[n - 1];
  });
}

/** Only the bare edit instruction is eligible. A request to read, check,
 *  explain or repeat a location still gets the lookup. */
export function promptFocus(payload, view, root, repo, lookup, token, deadline) {
  try {
    if (!lookup.compact || !enabled(payload, view)) return {};
    const search = lookup.op === "code.search";
    if (
      !search &&
      !(lookup.op === "code.symbol" && /^(fix|edit|change|update) [\w./-]+:\d+[.!]?$/i.test(payload.prompt))
    )
      return {};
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
    if (search) return { paths: active.map((e) => e.path) };
    const [p, line] = lookup.name.split(":");
    const read = active.find((e) => e.path === p)?.read;
    if (!read || line < read.first || line >= read.first + read.count || view.everOff) return {};
    return { visible: delivered(payload, read, path.join(root, p), files.get(p).blob) };
  } catch {
    return {};
  }
}
