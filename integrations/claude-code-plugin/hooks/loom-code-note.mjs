#!/usr/bin/env node
// loom-code-note — PostToolUse on the Loom code tools and `loom_op`, and PreCompact.
//
// A code answer holds the text of the indexed commit. This hook compares the files the
// answer names, and for a list of callers the files it does not name, with the checkout,
// and adds a line for each that differs (lib/code-note.mjs), so the agent goes by its
// own files. It compares by git alone and makes no request; an answer about another
// repository, a pull request or another commit gets no line.
//
// With `working_tree` set to `send` by the person (workingTreeMode, lib/code-note.mjs) it
// asks the server the same question once more with the source files changed here, and says
// what they change in place of the line for each file that was read. The agent's own call
// and its answer stay as they are, so no file text enters the transcript or a capture. An
// older server, a slow one or a refusal leaves the lines git alone gives.
//
// A checkout where git does not answer in time gets the one line that says Loom cannot
// compare it, once a session. After two such answers in a row the session's next ones
// start no git for ten minutes.
//
// Before a compaction it forgets which files it named, since the lines leave the context.
// It runs off the record too, where it sends nothing.

import {
  OFFER,
  SENT_OPS,
  answerCommit,
  askedName,
  changedFiles,
  changesLine,
  driftNote,
  forgetSeen,
  givesList,
  isSource,
  notChecked,
  seenPath,
  staleFiles,
  workingFiles,
  workingTreeMode,
  workingTreeWord,
} from "../lib/code-note.mjs";
import { onceNotice } from "../lib/attention.mjs";
import { answerBody, briefingPaths, codeCall, codeResponsePaths } from "../lib/code-answer.mjs";
import { gitMs, localChanges, servedCommit, worktreeEntries } from "../lib/code-policy.mjs";
import {
  checkoutRemote,
  envSwitch,
  gitToplevel,
  holdsSecret,
  hookLine,
  okBody,
  planeEnabled,
  postBoundedResult,
  quietNotices,
  readStdinJson,
  repoHeader,
  repoIdentity,
  runHookMain,
  scheduleExit,
  settingWord,
} from "../lib/loom-client.mjs";
import { hintPayload } from "../lib/mentor-hint.mjs";
import { readCache } from "../lib/repo-due.mjs";
import { lastLookup, scopeKey } from "../lib/repo-scope.mjs";
import { ownsMcpEntry } from "../lib/session-start.mjs";
import { offView } from "../lib/session-switches.mjs";
import { readJsonFile, readSessionState, writeJsonFile, writeSessionState } from "../lib/tmp-state.mjs";

const EVENT = process.argv[2] || "";
const GIT_MS = 2_400;
const EXIT_MS = 2_500;
const SLOW_MAX = 2;
const PAUSE_MS = 10 * 60 * 1000;
// The session's `told` (driftNote's), its slow comparisons in a row, and until when
// none is tried.
const SESSION = "code-note-session";

// Their answers name files and show no line of them.
const NO_LINES = new Set([
  "code.files",
  "code.history",
  "code.bisect_candidates",
  "code.test_home",
  "code.repo.set_documents",
  "code.repo_set_documents", // as `loom_op` also takes it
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

/** The answer to the same question given the `edited` files' text: `line`, what they change
 *  in it, `missed`, the files it was not checked against, and `covered`, those whose lines
 *  `line` settles; null when nothing was checked. One request, asked once. */
async function checkEdits({ op, input, body, payload, root, entry, edited, deadline }) {
  const { files, deleted, skipped } = workingFiles(root, edited, { deadline });
  const sent = [...Object.keys(files), ...deleted];
  if (!sent.length) return { line: "", missed: notChecked(skipped), covered: [] };
  const gitTime = gitMs(deadline);
  if (!gitTime) return null;
  // The checkout's own remote, not LOOM_REPO_REMOTE: whose files these are.
  const repo = repoIdentity(checkoutRemote(root, { top: root, timeoutMs: gitTime }));
  const timeoutMs = deadline - Date.now() - 100;
  // Read again: the person may have gone off the record since the hook started.
  if (timeoutMs <= 0 || offView(payload).off) return null;
  const asked = { ...input, org: entry.org, namespace: entry.namespace };
  const again = { ...asked, working_files: files, working_deleted: deleted };
  const answer = okBody(await postBoundedResult(op, again, { timeoutMs, headers: repoHeader({ repo }) }));
  if (answer?.overlay !== true || !(answer.overlay_changes_known || answer.overlay_changes?.length)) return null;
  const unused = answer.overlay_unused ?? [];
  const checked = sent.filter((p) => !unused.some((f) => f.path === p));
  const stale = staleFiles(body, answer, checked);
  const line = checked.length ? changesLine(answer, { op, checked: checked.length, same: !stale.length }) : "";
  const missed = notChecked([...skipped, ...unused]);
  // Left out whole: redactSecrets reads the scope in `auth::token::refresh` as an assignment.
  if (holdsSecret(line)) return { line: "", missed, covered: [] };
  // A list the server does not call complete can lack a change in any of the files.
  return { line, missed, covered: answer.overlay_changes_known ? checked.filter((p) => !stale.includes(p)) : [] };
}

/** The offer of `working_tree`, once on a machine: to the person, where the host shows one
 *  a hook's systemMessage, and never to the agent. An install writes the option's default
 *  out, so `note` there is no choice; in the environment it is one. */
function offer() {
  const chosen = settingWord(process.env.LOOM_WORKING_TREE) || !["", "note"].includes(workingTreeWord());
  if (chosen || !ownsMcpEntry()) return null;
  const notice = { key: "working-tree-offer", text: OFFER, once: true, machine: true, routine: true };
  return onceNotice(notice, { systemMessage: true, quiet: quietNotices() });
}

async function main() {
  const deadline = Date.now() + GIT_MS;
  scheduleExit(0, EXIT_MS);
  if (!planeEnabled("code")) return undefined;
  const payload = await readStdinJson();
  if (EVENT === "PreCompact") return forgetSeen(payload.session_id);
  const { op, input } = codeCall(payload) ?? {};
  const body = op && !NO_LINES.has(op) ? answerBody(payload.tool_response) : null;
  if (!body) return undefined;
  const paths = [...codeResponsePaths(body, { max: Infinity }), ...briefingPaths(body)];
  const isList = givesList(op, input, body);
  // An answer that found nothing is asked again too: an edited file may define the name.
  // The server takes no files with `presence`, which reads other repositories.
  const mayAsk = SENT_OPS.has(op) && !input.presence && workingTreeWord() === "send";
  if (!paths.length && !isList && !mayAsk) return undefined;
  const session = readSessionState(SESSION, payload.session_id);
  if (session.pausedUntil > Date.now()) return undefined;
  const checkout = answeredCheckout(op, input, body, payload.cwd || process.cwd());
  if (!checkout) return undefined;

  const { root, entry } = checkout;
  const { as_of: at } = body; // a diagram and a rename plan give the commit as text
  const short = typeof at === "string" ? at : String(at?.commit ?? "");
  const compare = (asOf, offline) => localChanges(root, { ...entry, asOf }, { offline, deadline });
  // What git alone can tell comes first: the search for consent and a slow server take no
  // line from it, and are no reason to pause, as a slow comparison is.
  const entries = worktreeEntries(root, deadline);
  const asOf = answerCommit(root, short, entry, deadline);
  let state = await compare(asOf, true);
  if (state.cause === "no_head") return undefined; // no commit to compare
  const slow = !entries || state.cause === "no_time" ? (session.slow || 0) + 1 : 0;
  const changedHere = () => [...(entries ?? []).map((e) => e.path), ...(state.mine ?? [])];
  // An outline is of one file: no other edit bears on it.
  const bears = (p) => isSource(p, entry.prefixes) && (op !== "code.outline" || p === body.path);
  const unknown = ["as_of_unknown", "not_asked"].includes(state.cause);
  // The search reads every tracked settings file, so it runs only where a file could go.
  const maySend = mayAsk && (unknown || changedHere().some(bears));
  const asks = maySend && !offView(payload).off && workingTreeMode({ root, deadline }).mode === "send";
  // The requests' line headers ask git: asked here, so that their time counts.
  if (asks) hookLine(payload);
  if (asks && unknown) state = await compare(asOf || (await servedCommit(root, short, entry, { deadline })), false);
  const mine = new Set(changedHere());
  const wanted = new Set(isList || asks ? [...paths, ...mine] : paths);
  const changed = changedFiles(root, state, entries ?? [], wanted);
  const compared = Boolean(entries && state.mine) && (state.mode === "local" || state.mode === "server");
  const edited = [...mine].filter((p) => changed.has(p) && bears(p));
  const checked =
    asks && compared && edited.length
      ? await checkEdits({ op, input, body, payload, root, entry, edited, deadline })
      : null;
  for (const p of checked?.covered ?? []) changed.delete(p);
  const seenFile = seenPath(payload.session_id, payload.agent_id);
  const note = driftNote({
    paths,
    changed,
    mine,
    isList,
    name: askedName(input, body),
    cut: body.truncated === true,
    compared,
    prefixes: entry.prefixes,
    state: { seen: readJsonFile(seenFile).seen ?? {}, told: session.told === true },
  });
  writeJsonFile(seenFile, { v: 1, seen: note.state.seen });
  const pausedUntil = slow >= SLOW_MAX ? Date.now() + PAUSE_MS : 0;
  writeSessionState(SESSION, payload.session_id, { v: 1, told: note.state.told, slow, pausedUntil });
  // What was not checked is said beside a line it bears on, never alone.
  const { line = "", missed = "" } = checked ?? {};
  const lines = line ? [`${line} ${missed}`.trim(), note.text] : note.text ? [note.text, missed] : [];
  const shown = hintPayload(lines.filter(Boolean).join("\n"));
  const isAboutEdit = note.text && edited.some((p) => isList || paths.includes(p));
  return shown && { ...shown, ...(isAboutEdit ? offer() : null) };
}

runHookMain(main);
