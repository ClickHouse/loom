#!/usr/bin/env node
// loom-prompt-recall — UserPromptSubmit.
//
// With a case key in memory mode, one exact read replaces prompt search
// (lib/case-recall.mjs). Otherwise:
// One bounded context.pack(mode=task) restricted to the planes a prompt can
// use mid-session — memories, decisions, procedures — with the prompt as the
// query. Injects the records the session was not shown since its last
// compaction (lib/shown-records.mjs; each plane's under its tag, memories that
// answer alone under none): the home namespace's only when memory is not
// abstaining and its retrieval_confidence clears the bar, the person's own
// private notes about the namespace by the same rule on the verdict of their
// own search, the rows of the namespaces the user took up after them, on the
// server's own verdict for each namespace (lib/prompt-recall.mjs). Whole
// records (one is cut, at a sentence and with its key, only when it is the one
// record there is to give), and none that states code as it was before a
// change the checkout's HEAD already holds. A record linked to a file of the
// checkout that the prompt does not name is one line, its key and that file:
// loom-file-context adds the record at a read of the file (lib/prompt-recall.mjs).
// A prompt that asks about past sessions ("why did we", "last time": a history
// cue) also asks for the past-session turns that hold its words, on at most
// three prompts a session, the first included; they follow the memories. The
// read goes under the session's run (recallHeaders), so a hook write that
// restates what it served carries its label. The server records it there only
// once the run began: in a session that opened its own connection, the first
// prompt's read goes out before the run's begin, which the prompt's detached
// copy sends, and labels no write.
//
// Before the records, the team vocabulary terms the prompt names that this
// agent context was not told yet (lib/vocabulary.mjs): matched on this machine
// from the session start's manifest, or the server's decision where the recall
// ran, and asked of `namespace.try_ontology` only when the manifest could not
// answer. A refusal of the token by the recall's pack or the try removes the
// session's files. It follows the same off-the-record and `loom: no-recall`
// switches as recall, not its modes: a prompt whose recall is spent still gets
// its terms.
//
// Under `topic` the gate of lib/topic-shift.mjs reads each prompt on this machine, before
// any request, and memory is asked where the topic changed. What the session's prompts
// named is kept as hashes in $TMPDIR. A `loom: no-recall` prompt is read there too, so that
// its follow-up is no new topic, and asks for nothing.
//
// While the session's recall is paused (lib/recall-gate.mjs) nothing is sent: a
// first prompt's recall is not spent, and terms matched on this machine still
// come. A prompt that was due a recall and got no record is noted there with its
// reason, for the status command.
//
//   LOOM_PROMPT_RECALL=first           (default) one attempt, on the first qualifying prompt;
//                                      a later prompt with a history cue asks for turns alone
//   LOOM_PROMPT_RECALL=topic           `first`, and each prompt that starts another topic, at
//                                      most four more that add records and eight asked, and
//                                      the first qualifying prompt after each compaction
//   LOOM_PROMPT_RECALL=on|off          every qualifying prompt | never
//                                      (the install option `prompt_recall` does the same;
//                                      true, yes and 1 read as on, any other value as off)
//   LOOM_PROMPT_CONTEXT=off            never, whatever the mode above, and no team
//                                      vocabulary (the install option `prompt_context`)
//   LOOM_VOCABULARY=off                no team vocabulary (the install option `vocabulary`)
//   LOOM_PROMPT_RECALL_MIN_CONF=0.5    skip the home namespace's records and the private
//                                      notes below this retrieval_confidence
//   LOOM_PROMPT_RECALL_TOP_K=3         hits per plane
//   LOOM_PROMPT_RECALL_BUDGET=600      context.pack token_budget
//   LOOM_PROMPT_RECALL_MAX_CHARS=1600  injected text cap; a record that does not fit is left
//                                      out, and the first is cut to the cap, at a sentence,
//                                      when none fits
//   LOOM_PROMPT_RECALL_FORMAT=full     whole records | pointers: one line for each record, its
//                                      labels and first sentence, 700 characters in all

import fs from "node:fs";
import path from "node:path";
import { caseInPrompt, caseKey, readCase } from "../lib/case-recall.mjs";
import { hookClient } from "../lib/hook-client.mjs";
import {
  envSwitch,
  gitToplevel,
  okBody,
  pathUnder,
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
import { checkoutRepoIds, holdPromptRecords } from "../lib/file-context.mjs";
import {
  codeLookup,
  historyCue,
  historyQuery,
  hostNotice,
  memoryRequested,
  pickAsked,
  searchQuery,
  shouldRecall,
} from "../lib/prompt-pack.mjs";
import {
  acceptedSections,
  heldCommits,
  leftToFileHook,
  MEMORY_SECTIONS,
  RECALL_SECTIONS,
  recallBody,
  recallBoundMs,
  recallPayload,
  recallSettings,
  renderRecall,
  sentQuery,
} from "../lib/prompt-recall.mjs";
import { sessionPathKeys } from "../lib/session-paths.mjs";
import {
  answeredCall,
  likelyUsedLib,
  mayRecall,
  noteAdded,
  noteCall,
  noteSilent,
  recallHeaders,
} from "../lib/recall-gate.mjs";
import { readCache } from "../lib/repo-due.mjs";
import { stripSwitch } from "../lib/session-switches.mjs";
import { addShown, compactedAt, shown } from "../lib/shown-records.mjs";
import { readCursor, readJsonFile, sessionStatePath, writeCursor, writeJsonFile } from "../lib/tmp-state.mjs";
import { askedTopic, newTopic, topicStep } from "../lib/topic-shift.mjs";
import {
  addHeld,
  addSeen,
  agentKeyOf,
  askVocabulary,
  forgetVocabulary,
  localVocabulary,
  promptVocabulary,
  readHeld,
  readSeen,
  readVocabularyMatch,
  vocabularyContext,
} from "../lib/vocabulary.mjs";

// "first" recalls once, when the task is stated, and leaves later lookups to
// the model: one bounded call per session. "topic" recalls again when the task changes.
const MODE = promptRecallMode();
const CASE_KEY = caseKey();
const ENABLED = planeEnabled("memory") && MODE !== "off";
const VOCABULARY = !CASE_KEY && planeEnabled("memory") && vocabularyMode() !== "off";
// loom-file-context's own switch: off, no read of a file adds a record.
const FILE_HOOK = envSwitch("LOOM_FILE_CONTEXT", true);
const { minConf: MIN_CONF, topK: TOP_K, budget: BUDGET, maxChars: MAX_CHARS, format: FORMAT } = recallSettings();

// The most prompts of a session that ask for past-session turns.
const HISTORY_PASSES = 3;

const firstMarkerPath = (sessionId) => sessionStatePath("prompt-recall-first", sessionId, { ext: "" });
// How many prompts of the session have asked for past-session turns.
const historyCountPath = (sessionId) => sessionStatePath("prompt-recall-history", sessionId, { ext: "" });

// The topic gate's state (newTopic, lib/topic-shift.mjs).
const topicPath = (sessionId) => sessionStatePath("prompt-recall-topic", sessionId);

/** Whether `rel` is a file of the checkout at `root`, as the file hook reads one. */
function checkoutFile(root, rel) {
  const abs = path.resolve(root, rel);
  try {
    return fs.statSync(abs).isFile() && pathUnder(root, abs) !== null;
  } catch {
    return false;
  }
}

/** `defer` for renderRecall: for each record of the pack that the file hook
 *  adds at a read of its file, that file, so the prompt gets its key and the
 *  file and not the whole record on likeness alone (leftToFileHook). None
 *  where no file hook follows, in pointers, for a prompt that asks memory, and outside a
 *  checkout of a repository this Loom indexes: memory.for_file follows a
 *  record's links only into the code namespace of the repository its request
 *  names, the checkout's own (the shared repository entry's primary
 *  namespace, read from the cache as the file hook reads it), so a place in
 *  another code namespace is no file of this checkout. git and the cache are
 *  asked only when the pack lists a place in code. */
function fileHookDefers(res, prompt, cwd, scope, asksMemory) {
  const places = res.section_meta?.memories?.code_places;
  if (!FILE_HOOK || FORMAT === "pointers" || asksMemory || !scope.repo) return undefined;
  if (!places || !Object.keys(places).length) return undefined;
  const root = gitToplevel(cwd);
  const entry = root ? readCache(root) : null;
  const sameOrg = !entry?.org || entry.org === scope.org;
  const codeNamespace = entry?.indexed && sameOrg ? String(entry.primaryNamespace || "") : "";
  if (!codeNamespace) return undefined;
  const isFile = (place) => place.code_namespace === codeNamespace && checkoutFile(root, String(place.path));
  return (cite) => leftToFileHook(places[cite], prompt, isFile);
}

/** The keys of the repository's rows that this prompt's session has in the
 *  plugin's own lines (hooks/loom-prompt-rows.mjs), under that hook's conditions:
 *  a bug report of a Claude Code session with an id, in a checkout whose
 *  repository has an id, with the test report on; the test cost row where the
 *  session has the report, the command conventions row and the command cost
 *  row where the session is told them (`conventionsOn`). The rows are
 *  memories of the namespace the recall searches and match every prompt
 *  about the repository: the pack is asked to leave them out
 *  (`exclude_keys`), so its hits are the next ones. A row that gives no line
 *  (lib/test-cost.mjs, lib/command-flags.mjs, lib/command-cost.mjs) is left
 *  out too.
 *  The rows' libraries are loaded only for a bug report of Claude Code. */
async function rowsInOwnLines(sessionId, prompt, token, cwd, scope) {
  if (hookClient() !== "claude-code" || !sessionId || !scope.repo?.id) return [];
  if (!pickAsked(codeLookup(prompt, token), token) || !gitToplevel(cwd)) return [];
  const [{ conventionsOn, seenReport, testReportOn }, { costKey }, { flagsKey }, { commandsKey }] = await Promise.all([
    import("../lib/test-report.mjs"),
    import("../lib/test-cost.mjs"),
    import("../lib/command-flags.mjs"),
    import("../lib/command-cost.mjs"),
  ]);
  if (!testReportOn()) return [];
  const told = conventionsOn();
  return [seenReport(sessionId) && costKey(scope), told && flagsKey(scope), told && commandsKey(scope)].filter(Boolean);
}

export function firstPromptDone(sessionId) {
  return fs.existsSync(firstMarkerPath(sessionId));
}

export function markFirstPromptDone(sessionId) {
  writeCursor(firstMarkerPath(sessionId), Date.now());
}

function historyPassesLeft(sessionId) {
  return HISTORY_PASSES - readCursor(historyCountPath(sessionId));
}

function markHistoryPass(sessionId) {
  const file = historyCountPath(sessionId);
  writeCursor(file, readCursor(file) + 1);
}

/** The pack sections a prompt asks for. One that is due no recall of `memories` gets here
 *  only with a history pass, and asks for the turns alone. */
function sectionsFor(historyPass, memories) {
  if (!memories) return ["conversations"];
  return historyPass ? RECALL_SECTIONS : MEMORY_SECTIONS;
}

/** What the topic gate says of `prompt`, whose terms are kept for the next one (topicStep).
 *  A session that recalled and has no state changed its mode or lost the file: all of it
 *  looks new, so the prompt fills the state and is no change. */
function readTopic(session, prompt) {
  const had = readJsonFile(topicPath(session), null);
  const recalled = firstPromptDone(session);
  const fresh = had !== null && recalled && compactedAt(session) > had.askedMs;
  const step = topicStep(prompt, had ?? newTopic(), { seenPaths: () => sessionPathKeys(session), fresh });
  writeJsonFile(topicPath(session), step.state);
  return had === null && recalled ? { ...step, fire: false, why: "same_topic" } : step;
}

/** What starts a prompt's request, as recallHeaders names it. */
function triggerOf({ firstDone, memories, step }) {
  if (MODE === "on" || !memories) return "prompt";
  if (!firstDone) return "first_prompt";
  return step.why === "compaction" ? "compaction" : "topic";
}

/** The prompt's recall, or null where its gates or the session's pause (`paused`) keep it
 *  from running. {res, refused, cites, whole, printed, text, silent}: the pack's answer
 *  (null when none came), whether the server refused its token for good (refusedToken), the
 *  citations of the records it adds and of those it gives whole, the records it prints
 *  (renderRecall's), the text to print, and with no text the reason (noteSilent).
 *  `vocabulary`: the session holds a match file, so the pack is asked for the server's
 *  vocabulary decision less `seen`. `step`: readTopic's answer under `topic`, else null.
 *  `topic`: the gate's state where the records this recall adds count toward its limit,
 *  else null. */
async function recall(payload, prompt, token, { cwd, scopeOf, bound, vocabulary, seen, paused, step }) {
  const session = payload.session_id;
  const firstDone = (MODE !== "on" || Boolean(CASE_KEY)) && firstPromptDone(session);
  // A prompt that names a definition is the code index's to answer, where the code
  // plane runs: by the pointers when they are on, else by the agent's own lookup.
  const lookup = MODE !== "on" && planeEnabled("code") ? codeLookup(prompt, token) : null;
  // A question about past sessions asks memory here: it qualifies for recall, and its
  // file-linked records come whole (fileHookDefers). memoryRequested leaves it out, so
  // it keeps its code pointers.
  const asksMemory =
    historyCue(prompt) ||
    memoryRequested(prompt) ||
    /\b(?:remember|recall|memory|memories|decisions?|conventions?|lessons?|preferences?|constraints?)\b/i.test(
      searchQuery(prompt),
    );
  const namedCodeOnly = lookup?.name && !asksMemory;
  if (!shouldRecall(prompt, asksMemory) || namedCodeOnly) {
    // Under `first` no recall is due after the first one: nothing to explain.
    if (MODE !== "first" || !firstDone) noteSilent(session, "no_task");
    return null;
  }
  if (CASE_KEY) {
    if (payload.agent_id || !session || firstDone || !caseInPrompt(CASE_KEY, prompt, token)) return null;
    if (paused) {
      noteSilent(session, "paused");
      return null;
    }
    // Claim the single read even when two prompts arrive together. No state, no lookup.
    try {
      fs.closeSync(fs.openSync(firstMarkerPath(session), "wx", 0o600));
    } catch {
      return null;
    }
    const scope = scopeOf();
    return readCase(CASE_KEY, scope, payload, {
      token,
      bound,
      minConf: MIN_CONF,
      maxChars: MAX_CHARS,
      repoIds: checkoutRepoIds(scope, cwd),
    });
  }
  // A prompt with a history cue asks for past-session turns, on at most
  // HISTORY_PASSES prompts a session, searched without the cue phrases, which say
  // when, not what. A prompt without a cue never does, nor one of cue phrases alone
  // (cueQuery ""), which leaves no word to search the turns for.
  const cueQuery = historyCue(prompt) ? historyQuery(prompt) : "";
  const historyPass = cueQuery !== "" && historyPassesLeft(session) > 0;
  const memories = !firstDone || Boolean(step?.fire);
  if (!memories && !historyPass) {
    noteSilent(session, step?.why);
    return null;
  }
  if (paused) {
    noteSilent(session, "paused");
    return null;
  }
  const sections = sectionsFor(historyPass, memories);
  const trigger = triggerOf({ firstDone, memories, step });
  if (trigger === "first_prompt") markFirstPromptDone(session);
  if (historyPass) markHistoryPass(session);
  // Kept before the request: one that is not answered counts too.
  const asked = memories && step ? askedTopic(step.state, { counted: trigger === "topic", now: Date.now() }) : null;
  if (asked) writeJsonFile(topicPath(session), asked);
  const topic = trigger === "topic" ? asked : null;

  const query = historyPass ? cueQuery : prompt;
  const scope = scopeOf();
  const excludeKeys = await rowsInOwnLines(session, prompt, token, cwd, scope);
  const sent = await postBoundedResult(
    "context.pack",
    recallBody(scope, payload, prompt, {
      budget: BUDGET,
      topK: TOP_K,
      deadlineMs: bound,
      excludeKeys,
      sections,
      historyCue: historyPass,
      query,
      includeVocabulary: vocabulary,
      vocabularySeen: seen,
      // The server matches the text the local match read, not the history search's.
      vocabularyQuery: query !== prompt ? prompt : undefined,
    }),
    {
      token,
      serverUrl: resolveServerUrl(),
      timeoutMs: bound,
      // The server leaves out what the checkout's instruction file already says and
      // another repository's memories, and files what it shows under the session's run.
      headers: {
        ...repoHeader(scope),
        ...recallHeaders(payload, {
          trigger,
          repoIds: checkoutRepoIds(scope, cwd),
        }),
      },
    },
  );
  noteCall(session, { kind: "prompt", answered: answeredCall(sent) });
  const res = okBody(sent);
  const refused = refusedToken(sent);
  const accepted = acceptedSections(res, MIN_CONF);
  if (!accepted.size) {
    return {
      res,
      refused,
      topic,
      cites: [],
      whole: [],
      printed: [],
      text: "",
      silent: res ? "not_confident" : "no_answer",
    };
  }

  // The commits the pack lists that HEAD has, asked of git together and beside
  // the event's other scripts: the prompt waits a second for them at most.
  const held = await heldCommits(res, cwd);
  const before = shown(session, payload.agent_id);
  const {
    text,
    seen: after,
    whole,
    printed,
  } = renderRecall(res, before, {
    maxChars: MAX_CHARS,
    holds: (commit) => held.has(commit),
    defer: fileHookDefers(res, prompt, cwd, scope, asksMemory),
    accepted,
    format: FORMAT,
  });
  const cites = after.filter((cite) => !before.includes(cite));
  return { res, refused, topic, cites, whole, printed, text, silent: text ? "" : "nothing_new" };
}

/** The prompt's context. `wait`: the launcher's signal (loom-record), aborted once it no
 *  longer waits for the answer. */
async function answer(wait) {
  if (!ENABLED && !VOCABULARY) return undefined;
  const token = resolveToken();
  if (!token) return undefined;
  const payload = await readStdinJson();
  const may = mayRecall({ payload, kind: "prompt" });
  const paused = may.why === "paused";
  // Under Codex and the generic wiring the payload still holds the switch line.
  const prompt = stripSwitch(String(payload.prompt || ""));
  const session = payload.session_id;
  // Before the gate's answer: a prompt that asks for nothing is still on the record, and
  // its follow-up is no new topic. A host's own notice holds no word of the person's.
  const read = !CASE_KEY && MODE === "topic" && session && may.why !== "off_record" && !hostNotice(prompt);
  const step = read ? readTopic(session, prompt) : null;
  // No request, no vocabulary, and a first prompt's recall is not spent.
  if (!may.ok && !paused) return undefined;
  const agentKey = agentKeyOf(payload);
  // No match file: the session start found no term this session delivers.
  const match = VOCABULARY ? readVocabularyMatch(session) : null;
  const seen = match ? readSeen(session, agentKey) : [];
  const cwd = payload.cwd || process.cwd();
  // Resolved by the first request, if any: a prompt matched locally asks git nothing.
  let scope;
  const scopeOf = () => (scope ??= resolveScope(cwd));
  const bound = recallBoundMs();
  const ran = ENABLED
    ? await recall(payload, prompt, token, { cwd, scopeOf, bound, vocabulary: Boolean(match), seen, paused, step })
    : null;
  const vocab = match
    ? await promptVocabulary({
        local: localVocabulary(match, sentQuery(prompt), seen),
        res: ran?.res,
        refused: ran?.refused,
        // A definition stands in for its term's line only where it was given whole: one left
        // to the file hook or cut gave its key, not its text.
        held: ran ? new Set([...readHeld(session, agentKey), ...ran.whole]) : undefined,
        isStub: () => match.stub === true,
        // A recall the server did not answer spent the prompt's bound: no second request.
        ask: paused || (ran && !ran.res) ? null : () => askVocabulary(scopeOf(), sentQuery(prompt), seen, token, bound),
      })
    : null;
  if (vocab?.forget) forgetVocabulary(session);
  const likely = ran?.printed.length ? await likelyUsedLib() : null;
  // An answer the launcher no longer waits for is never printed: its records are not shown,
  // nor its terms told. Checked after the last await: either request can outlast the wait.
  if (wait?.aborted) {
    if (ran) noteSilent(session, "no_answer");
    return undefined;
  }
  if (ran) {
    addShown(session, payload.agent_id, ran.cites);
    noteAdded(session, { kind: "prompt", notes: ran.cites.length });
    if (ran.topic && ran.cites.length) {
      writeJsonFile(topicPath(session), { ...ran.topic, added: ran.topic.added + 1 });
    }
    noteSilent(session, ran.silent);
    // A record given whole here is not printed again at a read of its file.
    if (FILE_HOOK) holdPromptRecords(session, ran.whole);
    likely?.noteServed(session, payload.agent_id, likely.packRecords(ran.printed, scopeOf().namespace));
  }
  if (vocab) {
    addSeen(session, agentKey, vocab.seenIds);
    // `forget` has just removed the match and paths files: nothing reads what was given
    // whole before the next start clears it.
    if (ran && !vocab.forget) addHeld(session, agentKey, ran.whole);
  }
  const text = [vocab?.block ? vocabularyContext(vocab.block.text) : "", ran?.text || ""].filter(Boolean).join("\n\n");
  return text ? recallPayload(text) : undefined;
}

async function main(wait) {
  try {
    return await answer(wait);
  } finally {
    scheduleExit(0);
  }
}

if (process.env.LOOM_HOOK_NO_MAIN !== "1") runHookMain(main);
