#!/usr/bin/env node
// loom-code-note — PostToolUse on the Loom code tools, and PreCompact.
//
// A code answer holds the text of the indexed commit. This hook compares the files the
// answer names, and for a list of callers the files it does not name, with the checkout,
// and adds a line for each that differs (lib/code-note.mjs), so the agent goes by its
// own files. It compares by git alone and makes no request; an answer about another
// repository, a pull request or another commit gets no line.
//
// A checkout where git does not answer in time gets the one line that says Loom cannot
// compare it, once a session. After two such answers in a row the session's next ones
// start no git for ten minutes.
//
// Before a compaction it forgets which files it named, since the lines leave the context.
// It runs off the record too: it sends nothing.

import {
  answerCommit,
  askedName,
  changedFiles,
  driftNote,
  forgetSeen,
  givesList,
  seenPath,
} from "../lib/code-note.mjs";
import { answerBody, codeOp, codeResponsePaths } from "../lib/code-answer.mjs";
import { localChanges, worktreeEntries } from "../lib/code-policy.mjs";
import { envSwitch, gitToplevel, planeEnabled, readStdinJson, runHookMain, scheduleExit } from "../lib/loom-client.mjs";
import { hintPayload } from "../lib/mentor-hint.mjs";
import { readCache } from "../lib/repo-due.mjs";
import { lastLookup, scopeKey } from "../lib/repo-scope.mjs";
import { readJsonFile, readSessionState, writeJsonFile, writeSessionState } from "../lib/tmp-state.mjs";

const EVENT = process.argv[2] || "";
const GIT_MS = 2_400;
const EXIT_MS = 2_500;
const SLOW_MAX = 2;
const PAUSE_MS = 10 * 60 * 1000;
// The session's `told` (driftNote's), its slow comparisons in a row, and until when
// none is tried.
const SESSION = "code-note-session";

// Their answers name files and show no line of them; a rename plan runs with the
// checkout's changed files left out of it.
const NO_LINES = new Set([
  "code.files",
  "code.history",
  "code.bisect_candidates",
  "code.test_home",
  "code.rename_plan",
]);

/** The namespace a call that names none is answered from: the MCP connection's, which is
 *  that of the directory the session started in (bin/loom-mcp-headers.mjs), wherever the
 *  agent is now. Claude Code names that directory; Codex stays in it. "" for a connection
 *  that carries none, where the server takes its own default. */
function connectionNamespace(entry) {
  if (!envSwitch("LOOM_MCP_CODE_SCOPE", true)) return "";
  const start = process.env.CLAUDE_PROJECT_DIR;
  return start ? lastLookup(scopeKey(gitToplevel(start)))?.namespace : entry.namespace;
}

/** The checkout's root and repository entry when the answer is about its repository at
 *  the indexed commit; null when it is not, or that cannot be told. */
function answeredCheckout(op, input, body, cwd) {
  if (input.pr_number || input.at_commit || input.to_sha || input.to_version || body.fanout) return null;
  // A group with one member left is searched as that member, which the answer does not
  // name. A walk given a group keeps its list to the one namespace.
  if (op === "code.search" && input.repo_group) return null;
  if (["deployment_default", "only_readable"].includes(body.source_basis)) return null;
  const root = gitToplevel(cwd);
  const entry = root ? readCache(root) : null;
  if (!entry?.indexed || !entry.namespace) return null;
  if (input.org && input.org !== entry.org) return null;
  // code.why takes a repository and says which namespace it read; a search of a list of
  // one is a search of that one.
  const named = input.repo ? body.namespace : input.namespaces?.[0] || input.namespace || connectionNamespace(entry);
  return named === entry.namespace ? { root, entry } : null;
}

async function main() {
  const deadline = Date.now() + GIT_MS;
  scheduleExit(0, EXIT_MS);
  if (!planeEnabled("code")) return undefined;
  const payload = await readStdinJson();
  if (EVENT === "PreCompact") return forgetSeen(payload.session_id);
  const op = codeOp(payload.tool_name);
  const body = op && !NO_LINES.has(op) ? answerBody(payload.tool_response) : null;
  if (!body) return undefined;
  const input = payload.tool_input || {};
  const paths = codeResponsePaths(body, { max: Infinity });
  const isList = givesList(op, input, body);
  if (!paths.length && !isList) return undefined;
  const session = readSessionState(SESSION, payload.session_id);
  if (session.pausedUntil > Date.now()) return undefined;
  const checkout = answeredCheckout(op, input, body, payload.cwd || process.cwd());
  if (!checkout) return undefined;

  const { root, entry } = checkout;
  const asOf = answerCommit(root, String(body.as_of?.commit ?? ""), entry, deadline);
  const state = await localChanges(root, { ...entry, asOf }, { offline: true, deadline });
  if (state.cause === "no_head") return undefined; // no commit to compare
  const entries = worktreeEntries(root, deadline);
  const slow = !entries || state.cause === "no_time" ? (session.slow || 0) + 1 : 0;
  const mine = new Set([...(entries ?? []).map((e) => e.path), ...(state.mine ?? [])]);
  const wanted = new Set(isList ? [...paths, ...mine] : paths);
  const seenFile = seenPath(payload.session_id, payload.agent_id);
  const note = driftNote({
    paths,
    changed: changedFiles(root, state, entries ?? [], wanted),
    mine,
    isList,
    name: askedName(input, body),
    cut: body.truncated === true,
    compared: Boolean(entries && state.mine) && (state.mode === "local" || state.mode === "server"),
    prefixes: entry.prefixes,
    state: { seen: readJsonFile(seenFile).seen ?? {}, told: session.told === true },
  });
  writeJsonFile(seenFile, { v: 1, seen: note.state.seen });
  const pausedUntil = slow >= SLOW_MAX ? Date.now() + PAUSE_MS : 0;
  writeSessionState(SESSION, payload.session_id, { v: 1, told: note.state.told, slow, pausedUntil });
  return hintPayload(note.text);
}

runHookMain(main);
