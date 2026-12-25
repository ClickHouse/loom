#!/usr/bin/env node
// loom-subagent-recall — SubagentStart (Claude Code).
//
// A subagent starts with none of the session's context: the primer and the
// prompt's recall reach the main agent only. The event carries no task, so the
// query is the prompt of the parent's pending Agent call for the subagent's
// type, read from the tail of the parent's transcript (pendingTasks,
// lib/prompt-recall.mjs). The recall is the prompt's (hooks/loom-prompt-recall.mjs),
// under its switches and LOOM_PROMPT_RECALL_* bounds. What the main thread was
// shown is not in the subagent's context, so the subagent has its own list of
// shown records (lib/shown-records.mjs). Under `first` a subagent's task is
// its own first prompt, so every start asks; `off` asks at none, nor does a type
// that `no_recall_agents` names, nor a session of the holdout, nor a start while the
// session's recall is paused (lib/recall-gate.mjs). A record given whole is held for
// the subagent, so its read of the record's file does not print it again
// (loom-file-context). The read goes under the run the session's writes cite
// (runLabelHeaders), so a hook write that restates what it served carries its label.
//
// Where the session holds a team vocabulary match file (lib/vocabulary.mjs),
// the task's terms come first, from the server alone: the recall's pack
// decides them, or `namespace.try_ontology` with recall off. With no answer
// the subagent gets none, and a refusal of the token by either removes the
// session's files; the terms it was told are its own seen set.
//
// Before any of these switches the start is counted: the run's close says how many
// subagents the session had (recallRecord in lib/recall-gate.mjs). What the task names is
// noted there too: a memory gets no credit for it (lib/likely-used.mjs).

import { checkoutRepoIds, holdPromptRecords } from "../lib/file-context.mjs";
import { runLabelHeaders } from "../lib/run-citation.mjs";
import {
  envSwitch,
  okBody,
  planeEnabled,
  postBoundedResult,
  promptRecallMode,
  readStdinJson,
  refusedToken,
  repoHeader,
  resolveScope,
  resolveServerUrl,
  resolveToken,
  runHookMain,
  scheduleExit,
  vocabularyMode,
} from "../lib/loom-client.mjs";
import {
  acceptedSections,
  heldCommits,
  pendingTasks,
  recallBody,
  recallBoundMs,
  recallPayload,
  recallSettings,
  renderRecall,
  subagentQuery,
} from "../lib/prompt-recall.mjs";
import {
  answeredCall,
  likelyUsedLib,
  mayRecall,
  noteAdded,
  noteCall,
  noteSubagent,
  recallHeaders,
} from "../lib/recall-gate.mjs";
import { runLedgerEnabled } from "../lib/run-hook.mjs";
import { offView } from "../lib/session-switches.mjs";
import { addShown, shown } from "../lib/shown-records.mjs";
import { parseLines, readTail } from "../lib/transcript.mjs";
import {
  addSeen,
  agentKeyOf,
  askVocabulary,
  forgetVocabulary,
  hasVocabularyMatch,
  promptVocabulary,
  readVocabularyMatch,
  vocabularyContext,
} from "../lib/vocabulary.mjs";

/** The subagent's recall: {res, refused, held, text}: the pack's answer (null when none
 *  came), whether the server refused its token for good (refusedToken), the citations of
 *  the records it gives whole, as a Set, and the text to print. */
async function packRecall(scope, payload, query, token, bound, vocabulary) {
  const { minConf, topK, budget, maxChars, format } = recallSettings();
  const cwd = payload.cwd || process.cwd();
  const { session_id: session, agent_id: agentId } = payload;
  const labels = recallHeaders(payload, { trigger: "subagent", repoIds: checkoutRepoIds(scope, cwd) });
  const sent = await postBoundedResult(
    "context.pack",
    recallBody(scope, payload, query, {
      budget,
      topK,
      deadlineMs: bound,
      includeVocabulary: vocabulary,
    }),
    {
      token,
      serverUrl: resolveServerUrl(),
      timeoutMs: bound,
      headers: { ...repoHeader(scope), ...labels, ...runLabelHeaders(payload.session_id) },
    },
  );
  noteCall(session, { kind: "subagent", answered: answeredCall(sent) });
  const res = okBody(sent);
  const refused = refusedToken(sent);
  const accepted = acceptedSections(res, minConf);
  if (!accepted.size) return { res, refused, held: new Set(), text: "" };
  const held = await heldCommits(res, cwd);
  // Without its id the subagent's records would count as the main thread's.
  const before = agentId ? shown(session, agentId) : [];
  const { text, seen, whole, printed } = renderRecall(res, before, {
    maxChars,
    holds: (commit) => held.has(commit),
    accepted,
    format,
  });
  const added = seen.filter((cite) => !before.includes(cite));
  noteAdded(session, { kind: "subagent", notes: added.length });
  if (agentId) {
    addShown(session, agentId, added);
    if (envSwitch("LOOM_FILE_CONTEXT", true)) holdPromptRecords(session, whole, { agentId });
    const likely = printed.length ? await likelyUsedLib() : null;
    likely?.noteServed(session, agentId, likely.packRecords(printed, scope.namespace));
  }
  // A cut definition gave its key, not its text: its term's vocabulary line still comes.
  return { res, refused, held: new Set(whole), text };
}

async function recall() {
  const payload = await readStdinJson();
  const view = offView(payload);
  if (view.off) return undefined;
  if (planeEnabled("ledger") && runLedgerEnabled()) noteSubagent(payload.session_id);
  if (!planeEnabled("memory")) return undefined;
  const tasks = pendingTasks(parseLines(readTail(payload.transcript_path)), String(payload.agent_type || ""));
  // With no recall too: a search of the subagent can serve it the note that its task repeats.
  if (tasks.length) (await likelyUsedLib())?.noteSpoken(payload.session_id, tasks.join("\n"));
  const recallOn = promptRecallMode() !== "off";
  if (!recallOn && vocabularyMode() === "off") return undefined;
  const token = resolveToken();
  if (!token) return undefined;
  if (!mayRecall({ payload, kind: "subagent", view }).ok) return undefined;
  // Only that the session holds terms: the server matches the task.
  const vocabulary = vocabularyMode() !== "off" && hasVocabularyMatch(payload.session_id);
  if (!recallOn && !vocabulary) return undefined;
  const query = subagentQuery(tasks);
  if (!query) return undefined;
  const scope = resolveScope(payload.cwd || process.cwd());
  const bound = recallBoundMs();
  // A new subagent holds no term: no `vocabulary_seen`.
  const ran = recallOn ? await packRecall(scope, payload, query, token, bound, vocabulary) : null;
  const vocab = vocabulary
    ? await promptVocabulary({
        res: ran?.res,
        refused: ran?.refused,
        held: ran?.held,
        ask: ran ? null : () => askVocabulary(scope, query, [], token, bound),
        isStub: () => readVocabularyMatch(payload.session_id)?.stub === true,
      })
    : null;
  if (vocab?.forget) forgetVocabulary(payload.session_id);
  // Without its id the subagent's terms would count as the main thread's.
  if (vocab && payload.agent_id) addSeen(payload.session_id, agentKeyOf(payload), vocab.seenIds);
  const text = [vocab?.block ? vocabularyContext(vocab.block.text) : "", ran?.text || ""].filter(Boolean).join("\n\n");
  return text ? recallPayload(text, "SubagentStart") : undefined;
}

async function main() {
  try {
    return await recall();
  } finally {
    scheduleExit(0);
  }
}

runHookMain(main);
