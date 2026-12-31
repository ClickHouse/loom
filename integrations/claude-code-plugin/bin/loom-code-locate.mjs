#!/usr/bin/env node
// Read one question from stdin. Only a supported location lookup may
// reach the server. An unresolved question stays with the caller.

import { gitBefore } from "../lib/code-policy.mjs";
import {
  git,
  gitToplevel,
  okBody,
  planeEnabled,
  postBoundedResult,
  refusedToken,
  resolveServerUrl,
  resolveToken,
} from "../lib/loom-client.mjs";
import { useHooksServer } from "../lib/plugin-options.mjs";
import { codeLocations, codeLookup, lookupBody } from "../lib/prompt-pack.mjs";
import { lookupIndexedRepo, ownIndexed } from "../lib/repo-scope.mjs";

const CONSUMER = "loom-code-locate";
const LIMIT = 4096;
const EXIT = { found: 0, unavailable: 1, usage: 2, refused: 3, unresolved: 4 };

// Every git read here stays local, even in a partial clone. Not by the
// --no-lazy-fetch option: git before 2.44 exits on it. An older git may not
// know GIT_NO_LAZY_FETCH either, and an empty GIT_ALLOW_PROTOCOL refuses it
// every transport.
process.env.GIT_NO_LAZY_FETCH = "1";
process.env.GIT_ALLOW_PROTOCOL = "";

async function question() {
  const chunks = [];
  let bytes = 0;
  for await (const chunk of process.stdin) {
    bytes += chunk.length;
    if (bytes > LIMIT) return "";
    chunks.push(chunk);
  }
  const text = new TextDecoder("utf-8", { fatal: true }).decode(Buffer.concat(chunks)).replace(/\r?\n$/u, "");
  return /[\p{Cc}\p{Cf}\p{Zl}\p{Zp}]/u.test(text) ? "" : text.trim();
}

function sameCheckout(root, head, deadline) {
  if (gitBefore(deadline, ["rev-parse", "--verify", "HEAD"], root) !== head) return false;
  return (
    gitBefore(
      deadline,
      ["--no-optional-locks", "-c", "core.fsmonitor=false", "status", "--porcelain=v1", "--untracked-files=no"],
      root,
      true,
    ) === ""
  );
}

// The published path and dispatch carry a revision. A numbered
// definition may omit it, so compare both inputs with the Git blobs.
function trackedEvidence(root, deadline, answer, reply) {
  const units = answer.kind === "traceback" ? reply.definitions : [];
  const paths = new Set([...units, ...answer.locations].map((row) => row.path));
  const files = gitBefore(
    deadline,
    ["--no-replace-objects", "--literal-pathspecs", "ls-tree", "-z", answer.commit, "--", ...paths],
    root,
    true,
  );
  if (!files) return false;
  const ids = new Map();
  for (const entry of files.split("\0").filter(Boolean)) {
    const match = /^100(?:644|755) blob ([a-f0-9]{40})\t(.+)$/.exec(entry);
    if (!match || !paths.has(match[2])) return false;
    ids.set(match[2], match[1]);
  }
  if (ids.size !== paths.size) return false;
  return units.every((unit) => {
    const timeoutMs = Math.min(1000, deadline - Date.now());
    if (timeoutMs <= 0) return false;
    const blob = git(["--no-replace-objects", "cat-file", "blob", ids.get(unit.path)], root, {
      timeoutMs,
      raw: true,
      maxBuffer: 1024 * 1024,
      fallback: null,
    });
    if (blob === null || /[\0\uFFFD]/u.test(blob)) return false;
    const source = blob.replaceAll("\r\n", "\n").split("\n");
    if (source.at(-1) === "") source.pop();
    if (unit.start_line > source.length) return false;
    // An older definition can now be text inside a string.
    // Accept plain lines, comments and simple one-line docstrings above it.
    for (let i = 0; i < unit.start_line - 1; i++) {
      const line = source[i].trim();
      if (line.startsWith("#") || /^(?:"""[^"\\]*"""|'{3}[^'\\]*'{3})$/u.test(line)) continue;
      if (/["'\\\r\f\v]/u.test(line)) return false;
    }
    // A stale, shorter definition can match a prefix and hide a second
    // raise. Require the body to reach a dedent or the end of the file.
    const start = source[unit.start_line - 1];
    const indent = /^[ \t]*/.exec(start)[0];
    const next = source.slice(unit.end_line).find((line) => !/^[ \t]*(?:#|$)/.test(line));
    if (next && !indent.startsWith(/^[ \t]*/.exec(next)[0])) return false;
    const numbered = unit.body.replaceAll("\r\n", "\n").replace(/\n$/, "").split("\n");
    return numbered.every((line, i) => {
      const n = unit.start_line + i;
      return n <= source.length && line === n + "\t" + source[n - 1];
    });
  });
}

async function locate(prompt) {
  useHooksServer();
  if (!planeEnabled("code")) return { status: "refused" };
  const token = resolveToken();
  if (!token) return { status: "refused" };
  const lookup = codeLookup(prompt, token, { compact: true });
  if (!(lookup?.definitions || lookup?.dispatch || lookup?.traceback)) return { status: "unresolved" };

  const deadline = Date.now() + 6000;
  const root = gitToplevel(process.cwd());
  if (!root) return { status: "unresolved" };
  const serverUrl = resolveServerUrl();
  let denied = false;
  let unavailable = false;
  const { entry } = await lookupIndexedRepo(root, {
    cache: false,
    token,
    serverUrl,
    consumer: CONSUMER,
    timeoutMs: 3000,
    until: deadline,
    async post(op, body, options) {
      const res = await postBoundedResult(op, body, options);
      if (refusedToken(res)) denied = true;
      const reply = okBody(res);
      if (!reply) unavailable = true;
      return reply;
    },
  });
  if (denied || entry?.unreadable) return { status: "refused" };
  if (unavailable || entry?.unresolved || Date.now() >= deadline) return { status: "unavailable" };
  if (
    !ownIndexed(entry) ||
    !entry.org ||
    !entry.namespace ||
    entry.namespace === "-" ||
    !entry.searchable ||
    entry.status?.git_head !== entry.asOf ||
    !entry.asOf ||
    entry.status.fetch_overdue ||
    !sameCheckout(root, entry.asOf, deadline)
  )
    return { status: "unresolved" };

  const body = lookupBody(entry, lookup, { token });
  if (!body) return { status: "unresolved" };
  body.consumer = CONSUMER;
  const options = { token, serverUrl, timeoutMs: deadline - Date.now() };
  if (options.timeoutMs <= 0) return { status: "unavailable" };
  const result = lookup.dispatch
    ? await postBoundedResult("code.callers", body, options)
    : await postBoundedResult("code.edit_context", body, options);
  if (refusedToken(result)) return { status: "refused" };
  if (lookup.dispatch && result.status === 404 && result.body?.detail?.code === "RESOURCE_NOT_FOUND")
    return { status: "unresolved" };
  const reply = okBody(result);
  if (!reply || Date.now() >= deadline) return { status: "unavailable" };
  const answer = codeLocations(lookup, reply, entry, token);
  return answer && trackedEvidence(root, deadline, answer, reply) && sameCheckout(root, entry.asOf, deadline)
    ? answer
    : { status: "unresolved" };
}

async function main(args) {
  if (args.length !== 1 || args[0] !== "--stdin") return { status: "usage" };
  const prompt = await question().catch(() => "");
  if (!prompt) return { status: "usage" };
  return locate(prompt);
}

// Errors from git and the server may include local paths, source or credentials.
const result = await main(process.argv.slice(2)).catch(() => ({ status: "unavailable" }));
process.stdout.write(JSON.stringify(result) + "\n");
process.exitCode = EXIT[result.status];
