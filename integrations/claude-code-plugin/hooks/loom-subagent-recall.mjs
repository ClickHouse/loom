#!/usr/bin/env node
// loom-subagent-recall — SubagentStart (Claude Code).
//
// A subagent starts with none of the session's context: the primer and the
// prompt's recall reach the main agent only. The event carries no task, so the
// query is the prompt of the parent's pending Agent call for the subagent's
// type, read from the tail of the parent's transcript (subagentQuery,
// lib/prompt-recall.mjs). The recall is the prompt's (hooks/loom-prompt-recall.mjs),
// under its switches and LOOM_PROMPT_RECALL_* bounds. What the main thread was
// shown is not in the subagent's context, so the subagent has its own list of
// shown records (lib/shown-records.mjs). Under `first` a subagent's task is
// its own first prompt, so every start asks; `off` asks at none. A record given
// whole is held for the subagent, so its read of the record's file does not
// print it again (loom-file-context).
//
// Where the session holds a team vocabulary match file (lib/vocabulary.mjs),
// the task's terms come first, from the server alone: the recall's pack
// decides them, or `namespace.try_ontology` with recall off. With no answer
// the subagent gets none, and a refusal of the token by either removes the
// session's files; the terms it was told are its own seen set.

import { holdPromptRecords, runLabelHeaders } from "../lib/file-context.mjs";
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
  recallBody,
  recallBoundMs,
  recallPayload,
  recallSettings,
  renderRecall,
  subagentQuery,
} from "../lib/prompt-recall.mjs";
import { noRecallNow, offView } from "../lib/session-switches.mjs";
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
  const { minConf, topK, budget, maxChars } = recallSettings();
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
      headers: { ...repoHeader(scope), ...runLabelHeaders(payload.session_id) },
    },
  );
  const res = okBody(sent);
  const refused = refusedToken(sent);
  const accepted = acceptedSections(res, minConf);
  if (!accepted.size) return { res, refused, held: new Set(), text: "" };
  const cwd = payload.cwd || process.cwd();
  const held = await heldCommits(res, cwd);
  const { session_id: session, agent_id: agentId } = payload;
  // Without its id the subagent's records would count as the main thread's.
  const before = agentId ? shown(session, agentId) : [];
  const { text, seen, whole } = renderRecall(res, before, {
    maxChars,
    holds: (commit) => held.has(commit),
    accepted,
  });
  if (agentId) {
    addShown(
      session,
      agentId,
      seen.filter((cite) => !before.includes(cite)),
    );
    if (envSwitch("LOOM_FILE_CONTEXT", true)) holdPromptRecords(session, whole, { agentId });
  }
  // A cut definition gave its key, not its text: its term's vocabulary line still comes.
  return { res, refused, held: new Set(whole), text };
}

async function recall() {
  const recallOn = promptRecallMode() !== "off";
  if (!planeEnabled("memory") || (!recallOn && vocabularyMode() === "off")) return undefined;
  const token = resolveToken();
  if (!token) return undefined;
  const payload = await readStdinJson();
  // Off the record or under `loom: no-recall`: no request.
  const view = offView(payload);
  if (view.off || noRecallNow(payload, view, "SubagentStart")) return undefined;
  // Only that the session holds terms: the server matches the task.
  const vocabulary = vocabularyMode() !== "off" && hasVocabularyMatch(payload.session_id);
  if (!recallOn && !vocabulary) return undefined;
  const query = subagentQuery(parseLines(readTail(payload.transcript_path)), String(payload.agent_type || ""));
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
