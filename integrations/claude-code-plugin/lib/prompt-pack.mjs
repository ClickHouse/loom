// Pure helpers for the loom-prompt-pack UserPromptSubmit hook (unit-tested).
//
// Typed names use the corresponding code operation. A traceback comparison
// reads two named definitions under one deadline. Render pointers, respect abstention and
// confidence, hold each unit of a search answer to the place test on its own,
// send one pointer for a range and the ranges inside it, and deduplicate only
// within this response so later edits stay visible.

import { redactHead, redactSecrets } from "./loom-client.mjs";

export const MIN_PROMPT_CHARS = 12;

// The bound, in ms, of a prompt that asks the code index for no pick, where
// LOOM_PROMPT_PACK_TIMEOUT_MS names no other (hooks/loom-prompt-pack.mjs). A
// bug report's repository rows are waited for no longer than that
// (hooks/loom-prompt-rows.mjs).
export const PROMPT_TIMEOUT_MS = 2500;

// What a host opens a turn with that it writes itself, when a command it ran in the
// background ends: nobody asked anything, and its words name scripts, not the task.
const HOST_NOTICE = "<task-notification>";

/** Whether the host wrote `prompt`, not the person. */
export const hostNotice = (prompt) => prompt.trimStart().startsWith(HOST_NOTICE);

/** Skip short prompts ("yes", "continue", "/compact"), slash commands and a host's own notice. */
export function shouldAsk(prompt, minChars = MIN_PROMPT_CHARS) {
  const p = String(prompt || "").trim();
  if (p.length < minChars) return false;
  if (p.startsWith("/") || hostNotice(p)) return false;
  const query = searchQuery(p);
  if (
    SELF_CONTAINED_RE.test(query) ||
    LITERAL_QUERY_RE.test(query) ||
    LOCAL_QUERY_RE.test(query) ||
    CHAT_RE.test(query)
  )
    return false;
  // A question about a change in history is answered from git history: code pointers
  // only send the agent to read files that do not answer it.
  if (HISTORY_RE.test(searchQuery(p))) return false;
  return true;
}

const SELF_CONTAINED_RE =
  /^use only (?:the )?(?:(?:provided|supplied) )?(?:source|context|excerpt|evidence)\b|^return only this text\b/i;
const LITERAL_QUERY_RE =
  /^(?:find|locate|search for|grep for) (?:the )?(?:exact|literal) (?:error )?(?:text|string)\b/i;
const LOCAL_QUERY_RE =
  /^i (?:just )?(?:created|edited) (?:an? |the )?(?:untracked|uncommitted|unindexed)\b|^(?:review|inspect|read|use) (?:my|this|the) (?:uncommitted|untracked|unindexed|working[- ]tree)\b/i;
const CHAT_RE = /^(?:thanks(?:,? that(?:'s| is) all)?|thank you|hello|hi|good morning)[.!\s]*$/i;
const CONTINUATION_RE =
  /^(?:(?:yes|ok(?:ay)?),? )?(?:please )?(?:continue|proceed|resume|go ahead|keep going)(?: (?:where you left off|(?:with )?the (?:same|current) task))?(?:,? (?:please|and let me know when done))?[.!]?$/i;

// Match whole instructions. A second clause can name the bug or the change.
const WORKFLOW_START =
  /^(?:(?:ok(?:ay)?|yes|yeah|yep|thanks|thank you|sounds good|all right)[.,?!]? )?(?:(?:could|would|can|will) you |let's )?(?:please )?(?:just )?/;
const WORKFLOW_END = /(?: (?:now|again|once more|when you're done))?(?:,? (?:please|thanks|for me))?[.?!]?$/;
const WORKFLOW_ONLY = [
  /^(?:what(?:'s| is) (?:the (?:current )?(?:status|progress)|(?:still )?(?:left(?: to do)?|pending))|what remains)$/,
  /^(?:is (?:it|this|everything)|are we) (?:now )?(?:done|complete|finished)(?: yet)?$/,
  /^(?:which|how many) (?:prs|pull requests) (?:are )?(?:still )?(?:open|left|pending|merged|closed|done)$/,
  /^(?:any (?:updates?|progress)(?: on (?:this|that|it))?(?: yet)?|have you finished(?: yet)?|are you (?:done|still working on it))$/,
  /^(?:how (?:did (?:the )?(?:tests|checks|test run) go|far along are we)|how's it going)$/,
  /^show (?:me )?the (?:pr|pull request) (?:link|url)$/,
  /^check (?:the )?ci status(?: of (?:this|the) (?:pr|pull request))?$/,
  /^(?:is ci|are (?:all |the )?(?:checks|tests)) (?:passing|green)$/,
  /^(?:did (?:the )?(?:tests|checks) pass|have (?:the )?(?:tests|checks) passed)$/,
  /^check (?:whether|if) (?:the )?(?:tests|checks)(?: on (?:this|the current) (?:pr|pull request))? (?:passed|have passed)$/,
  /^(?:check|show(?: me)?) (?:the )?git status$/,
  /^(?:commit|push|commit and push) (?:the|my|these|all) changes$/,
  /^commit(?: (?:the|my|these|all) changes)? and push$/,
  /^push (?:this|the current) branch$/,
  /^(?:(?:commit and )?push(?: and|,? then) )?(?:open|create) a (?:draft )?(?:pr|pull request)$/,
  /^(?:squash and )?merge (?:(?:this|the) (?:pr|pull request)|(?:pr|pull request) #\d+)$/,
  /^(?:run|rerun|re-run) (?:all )?(?:the )?(?:(?:full|whole|relevant) )?(?:tests|checks|test suite|suite)$/,
  /^(?:continue|resume|proceed|carry on|keep going|go ahead|pick up)(?: (?:from )?where (?:we|you) (?:stopped|left off)| as planned| (?:with )?(?:it|that|the (?:rest|next step|remaining (?:work|tasks|items|steps))))?$/,
  /^(?:go ahead and )?(?:finish|complete|do) (?:(?:it|this|that)(?: up| off)?|everything|the rest|the (?:current |remaining )?(?:task|work)|(?:all )?(?:the )?remaining (?:tasks|items|steps))$/,
  /^(?:fix|resolve|investigate|diagnose|look into|test|retest|reproduce) (?:it|this|that|(?:this|that|the) (?:bug|issue|problem)|what went wrong)(?: there)?$/,
  /^(?:find|identify|diagnose|investigate|analyze|analyse|look into) (?:(?:this|that|the) (?:bug|problem|issue|root cause)|what went wrong)(?: and fix (?:it|this|that|the (?:bug|problem|issue)))?$/,
  /^(?:investigate|analyze|analyse|evaluate|figure out|find out)(?: deeply)? why(?: (?:it|this|that) (?:failed|happened|broke))? and fix(?: it| this| that)?$/,
  /^(?:(?:any idea |explain |tell me )?what went wrong|why did(?:n't)? (?:it|this|that) (?:work|fail|happen))$/,
  /^(?:that|it|this) (?:didn't work|is still broken|still fails|still doesn't work)$/,
  /^(?:have you (?:tested|finished)|did you (?:test|finish)) (?:it|this|that)(?: yet)?$/,
  /^(?:what do we have left|how far did you get|is (?:it|this) ready for review|still working on (?:it|this|that))$/,
];

function workflowOnly(text) {
  if (text.length > 128) return false;
  const line = text.toLowerCase().replaceAll("’", "'").replace(WORKFLOW_START, "").replace(WORKFLOW_END, "");
  return WORKFLOW_ONLY.some((pattern) => pattern.test(line));
}

/** A local code task can still need saved context; supplied-only tasks cannot. */
export function shouldRecall(prompt, asksMemory) {
  if (!asksMemory) return shouldAsk(prompt);
  const p = String(prompt || "").trim();
  const query = searchQuery(p);
  if (p.length < MIN_PROMPT_CHARS || p.startsWith("/") || hostNotice(p)) return false;
  return !SELF_CONTAINED_RE.test(query) && !CHAT_RE.test(query);
}

// A prompt that asks about past sessions ("why did we drop Redis", "last time the deploy
// failed", "have we tried pnpm"): its recall also asks for past-session turns. "why did I"
// is no cue: "why did I get this error" asks about the present. Nor is "the last time",
// a noun ("store the last time the user logged in"). The server drops these words from a
// cue's query (HISTORY_CUE_WORDS, server/knowledge/domain/session_refs.py), and its unit
// test reads them from this pattern.
export const HISTORY_CUE_RE =
  /\bwhy did we\b|\bwhat did (?:we|i) (?:decide|agree|settle|conclude)(?: on)? about\b|(?<!\bthe )\blast time\b|\bin (?:a|an|the|our) (?:previous|earlier|past|prior|last) (?:session|conversation|chat)\b|\bhave (?:we|i) (?:ever )?(?:seen|tried|discussed)\b/i;
// The same pattern for every cue in a text, to remove them all.
const EVERY_HISTORY_CUE_RE = new RegExp(HISTORY_CUE_RE.source, "gi");

const MEMORY_QUERY_RES = [
  /\b(?:did|have) (?:we|i) (?:decide|choose|say|save)\b|\bcite (?:the )?saved (?:decision|memory|preference)\b|^(?:remember|recall (?:our|my)|save (?:this|that) (?:fact|decision))\b/i,
  /^(?:recall|retrieve|find|show(?: me)?) (?:(?:the|my|our) )?(?:saved|recorded) (?:decisions?|memor(?:y|ies)|preferences?|conventions?|lessons?)\b/i,
  /^what (?:is|are) (?:my|our) (?:(?:saved|recorded) )?(?:decisions?|memor(?:y|ies)|preferences?|conventions?|lessons?)\b/i,
];

export function memoryRequested(prompt) {
  const query = searchQuery(prompt);
  return MEMORY_QUERY_RES.some((pattern) => pattern.test(query));
}

/** Whether the prompt's request asks about past sessions (HISTORY_CUE_RE). */
export function historyCue(prompt) {
  return HISTORY_CUE_RE.test(searchQuery(prompt));
}

/** The search text of a prompt that asks about past sessions: its request without the
 *  cue phrases, which say when, not what. "" when no word is left. */
export function historyQuery(prompt) {
  const rest = searchQuery(prompt).replace(EVERY_HISTORY_CUE_RE, " ").replace(/\s+/g, " ").trim();
  return /[\p{L}\p{N}]/u.test(rest) ? rest : "";
}

const NAME = "`?([A-Za-z_]\\w*(?:(?:::|\\.)[A-Za-z_]\\w*)*)`?";
const END_NAME = "(?=\\s|[?,;]|:(?!:)|\\.(?:\\s|$)|$)";
const DEFINITION_RES = [
  new RegExp(`^where is ${NAME} (?:defined|implemented)\\b`, "i"),
  new RegExp(`^(?:show|explain)(?: me)? (?:the )?(?:definition|implementation) of ${NAME}${END_NAME}`, "i"),
];
const CALLERS_RES = [
  new RegExp(`^(?:who|what) (?:directly )?calls ${NAME}${END_NAME}`, "i"),
  new RegExp(`^(?:(?:which|what) callers|(?:show|list)(?: me)? (?:the )?callers) of ${NAME}${END_NAME}`, "i"),
];
const IMPACT_RES = [
  new RegExp(`^what would changing ${NAME} affect\\b`, "i"),
  new RegExp(
    `^(?:what|which) (?:code|tests|files) (?:could|would|will|might) be affected if I change(?: how)? ${NAME}${END_NAME}`,
    "i",
  ),
];

const CODE_WORD =
  /\b(?:code|functions?|class|methods?|tests?|implementation|module|repo|repository|files?|symbols?|bug|errors?|failed|crash|regression|exception|traceback|panic|segfault|timeout|compiler|compile|stack trace)\b/i;
const CODE_SHAPE = /[a-z][A-Z]|\w_\w|::|[\w-]+\.[A-Za-z]\w*/;
const LOCATION = /^([A-Za-z0-9_-][A-Za-z0-9_.-]*\/)*[A-Za-z0-9_-][A-Za-z0-9_.-]*\.[A-Za-z0-9_]+:[1-9]\d{0,8}$/;
const FLOW = new RegExp(
  "^(?:show|trace|find) (?:me )?(?:the )?(?:call (?:path|chain)|flow) from " + NAME + " to " + NAME + "[.?!]?$",
  "i",
);
const IDENTIFIER = /^[A-Za-z_]\w*(?:(?:::|\.)[A-Za-z_]\w*)*$/;
const INDIRECT_NAME = /^(?:a|an|the|this|that|these|those|it|my|our|your)$/i;
const validName = (name, token) =>
  typeof name === "string" && name.length <= 256 && IDENTIFIER.test(name) && redactSecrets(name, token) === name;

const TRACE_REPLY_CHARS = 4096;
const EXCEPTION = /^([A-Z]\w{0,63})\((["'])([^"'\\`\r\n]{1,160})\2\)$/u;
const TRACE_FILE =
  /^(?:which|what) (?:single |one )?(?:python |source )?file (?:matches(?: (?:that|this|the) (?:physical |reported |traceback )?line(?: number)?)?|(?:has|contains) (?:that|the) raise (?:at|on) (?:that|the) (?:reported |physical )?line)(?:,? (?:counting|including) blank lines(?: from the top of the file)?)?\?$/i;

// Preserve the literal's whitespace. An unsupported comparison must never
// fall through to a search that sends the traceback as its query.
function tracebackLookup(prompt, token) {
  // Preserve ordinary definitions, callers and debugging questions. Only
  // comparisons can take the two-name route or need its refusal.
  const compare =
    /\b(?:(?:candidates|functions)\s*(?:are\b|:)|which\s+(?:one\s+)?of)\s*\S+\s+(?:and|or)\s+\S/iu.test(prompt) ||
    (/\S\s+or\s+\S/iu.test(prompt) &&
      /\b(?:either|which|whether|raised|candidates|came from|line\s+\d+)\b|#\d/iu.test(prompt));
  if (!compare) return undefined;
  if (!/\b(?:trace\s*back|stack\s*trace|backtrace)s?\b/i.test(prompt))
    return /\bline\s+\d+\b/i.test(prompt) && /\b(?:raise[ds]?|throws?|threw|exception|[a-z]+Error)\b/i.test(prompt)
      ? null
      : undefined;
  if (prompt.length > 768 || redactSecrets(prompt, token) !== prompt) return null;
  const report =
    /^(?:(?:a|the|my|our) )?(?:python )?(?:traceback|stack trace)(?: (?:says|reports|shows|points to))?:? (?:that )?([\s\S]+)\.\s+([^.]+\?)$/i.exec(
      prompt,
    );
  if (!report || !TRACE_FILE.test(report[2])) return null;
  const choices =
    /^(.+)(?:\.\s+it (?:came from|comes from|could be(?: from)?|was) (?:either )?|(?:\.\s+| in )either )(\S+) or (\S+)$/i.exec(
      report[1],
    ) ?? /^(.+)\.\s+(?:the )?(?:possible )?(?:candidates|functions) are (\S+) and (\S+)$/i.exec(report[1]);
  if (!choices) return null;
  const first = /^line ([1-9]\d{0,8})(?: (?:raised|raises|threw|throws)|:) (.+)$/i.exec(choices[1]);
  const last = /^(.+) (?:on|at) line ([1-9]\d{0,8})$/i.exec(choices[1]);
  if (!first && !last) return null;
  const literal = first ? first[2] : last[1];
  const error = EXCEPTION.exec(literal.replace(/^`(.+)`$/, "$1").replace(/^raise +/, ""));
  if (!error) return null;
  const [name, other] = choices.slice(2).map((word) => word.replace(/^`(.+)`$/, "$1"));
  if (name === other) return null;
  for (const candidate of [name, other]) {
    if (candidate === error[1] || candidate === error[3]) return null;
    if (!/^[A-Za-z_]\w{0,127}$/.test(candidate) || !validName(candidate, token)) return null;
  }
  const traceback = { line: Number(first ? first[1] : last[2]), kind: error[1], message: error[3] };
  return { op: "code.edit_context", compact: true, name, other, traceback };
}

// A path can name many definitions. Only treat a second sentence as
// part of this lookup if it describes which steps to include.
const DEFINITION_PATH =
  /^(?:what(?:'s| is) (?:the |a )?|(?:which|what) files? (?:define|contain) (?:the )?(?:functions|methods) (?:on|in) (?:the |a )?|(?:(?:what|which) (?:functions|methods) are|(?:list|show)(?: me)? (?:the )?(?:functions|methods)) (?:on|in) (?:the |a )?)call (?:chain|path) from (\S+) to (\S+?)$/i;
const PATH_DETAIL =
  /^(?:include|show|list) (?:both endpoints(?: and )?)?(?:(?:all|every|each) (?:intermediate )?(?:functions?|methods?|steps?|calls?|hops?))?(?:,? (?:in (?:call )?order|starting (?:with|from) the entry point))?[.!]?$/i;

function definitionPath(query, token) {
  if (query.length > 768) return undefined;
  const [head, detail, extra] = query.split(/(?<=[.?!]) /u);
  if (extra || (detail && !PATH_DETAIL.test(detail))) return undefined;
  const q = head.replace(/[.?!]$/, "");
  const route = DEFINITION_PATH.exec(q);
  const match = route ?? /^how does (\S+) (?:reach|call) (\S+)$/i.exec(q);
  if (!match) return undefined;
  const clean = (text) => text.replace(/^`(.+)`$/, "$1");
  const name = clean(match[1]);
  const flowTo = clean(match[2]);
  if (!route && ![match[1], match[2]].every((word) => CODE_SHAPE.test(word) || word.startsWith("`"))) return undefined;
  if (name === flowTo || !validName(name, token) || !validName(flowTo, token)) return null;
  return { op: "code.edit_context", name, flowTo, compact: true, definitions: true };
}

export const bareEdit = (text) => /^(fix|edit|change|update) [\w./-]+:\d+[.!]?$/i.test(text);

const DISPATCH_FILES =
  /^(?:(?:which|what) (?:three )?(?:source )?files (?:define|contain)|(?:list|show|give)(?: me)? (?:the )?(?:three )?(?:source )?files (?:for|defining|containing)) the (?:immediate|direct) caller of ([^\s,]+), (?:the dispatcher|([^\s,]+))(?: itself)?,? and (?:(?:its|the) selected handler|the handler (?:it|the dispatcher) (?:actually )?(?:selects|chooses))(?:,? in (?:that|call) order)?[.?!]?$/i;
const DISPATCH_ORDER =
  /^(?:show|list|give)(?: me)? (?:them|the files) in (?:that|call) order(?:,? and (?:leave out|omit|exclude|skip) (?:(?:unused|other|unselected) handlers|handlers that (?:never run|are never called)(?: on this route)?))?[.!]?$/i;

// A partial match could ask for a different order or exclude a file.
function dispatchLookup(text, token) {
  if (
    !/\bfiles (?:for|define|contain|defining|containing) the (?:direct|immediate) caller of \S+,/iu.test(text) ||
    !/\band (?:the |its |all )?(?:possible |selected )?handlers?\b/iu.test(text)
  )
    return undefined;
  if (text.length > 768) return null;
  const [question, order, extra] = text.split(/(?<=[.?!]) /u);
  if (extra || (order && !DISPATCH_ORDER.test(order))) return null;
  const match = DISPATCH_FILES.exec(question);
  if (!match) return null;
  const clean = (word) => word.replace(/^`(.+)`$/, "$1");
  const name = clean(match[1]);
  if (INDIRECT_NAME.test(name) || !validName(name, token) || (match[2] && clean(match[2]) !== name)) return null;
  return { op: "code.callers", compact: true, name, dispatch: true };
}

// Rechecks keep the ordinary ranking even when the question doesn't name a file.
export function requestsRecheck(text) {
  // A file named check.py is still an edit target.
  if (bareEdit(text)) return false;
  return /\b(?:verify|verification|confirm|check|validate|re-?(?:check|read|view|visit|verify|inspect)|read|inspect|again|repeat|independent(?:ly)?|(?:fresh|another|second) look)\b/i.test(
    text,
  );
}

const TEST_REQUEST =
  /^(?:and|then) (?:find|show|locate|identify|suggest)(?: me)? (?:the |a |its )?(?:closest |nearest |relevant |related |covering )?tests?[.!?]?$/i;

function compactLookup(prompt, query, token) {
  if (/```|~~~/u.test(prompt) || historyCue(prompt) || memoryRequested(query)) return null;
  // Answer instructions can reverse the requested order or limit the files.
  const whole = prompt.trim();
  const wrapper = /^<(question|task|issue|request|problem)>([^<>]+)<\/\1>$/iu.exec(whole);
  const question = wrapper?.[2].trim() ?? whole;
  const traceback = tracebackLookup(question, token);
  if (traceback !== undefined) return traceback;
  const chain = definitionPath(oneLine(question), token);
  if (chain !== undefined) return chain;
  const selected = dispatchLookup(oneLine(question), token);
  if (selected !== undefined) return selected;
  const flow = FLOW.exec(query);
  if (flow) {
    const [, name, flowTo] = flow;
    if (name === flowTo || !validName(name, token) || !validName(flowTo, token)) return null;
    return { op: "code.edit_context", name, flowTo, compact: true };
  }
  // A filename in a traceback or an instruction may have nothing to do with the edit.
  const target =
    /^(?:please )?(?:fix|edit|change|inspect|explain|review|read|open|update|locate|verify|check|double[- ]check|re-?(?:read|check|visit|inspect|verify))(?: (?:the )?(?:code|bug|error|function))?(?: (?:in|at))? (`?[^\s`]+`?)(?:[.,!?]|$|\s)/i.exec(
      query,
    );
  if (target) {
    const name = target[1].replace(/^`|`$/g, "").replace(/[.,!?]$/, "");
    if (name.length <= 256 && LOCATION.test(name)) {
      if (redactSecrets(name, token) !== name) return null;
      if (
        /^(?:please )?(?:fix|edit|change|update) /i.test(query) &&
        TEST_REQUEST.test(query.slice(target[0].length).trim())
      )
        return { op: "code.edit_context", name, localRead: true, compact: true };
      return { op: "code.symbol", name, includeBody: false, compact: true };
    }
  }
  return undefined;
}

/** Select only explicit named lookups; unclear code questions retain semantic search. */
export function codeLookup(prompt, token, { compact = false } = {}) {
  if (!shouldAsk(prompt)) {
    // A short file and line can still be an unambiguous edit or recheck.
    const brief = String(prompt || "").trim();
    if (compact && brief.length < MIN_PROMPT_CHARS && brief.includes(":"))
      return compactLookup(brief, brief, token) ?? null;
    return null;
  }
  // searchQuery can strip a second sentence that names the next task.
  const whole = oneLine(prompt);
  if (CONTINUATION_RE.test(whole) || workflowOnly(whole)) return null;
  const text = searchQuery(prompt);
  const query = text.slice(0, 2000);
  if (compact) {
    const direct = compactLookup(prompt, text, token);
    if (direct !== undefined) return direct;
  }
  if (/^what would (?:this change|these changes|it) (?:affect|impact)\b/i.test(query)) return null;
  for (const [op, patterns] of [
    ["code.symbol", DEFINITION_RES],
    ["code.callers", CALLERS_RES],
    ["code.impact", IMPACT_RES],
  ]) {
    for (const pattern of patterns) {
      const match = pattern.exec(query);
      if (!match) continue;
      const name = match[1];
      if (name.length > 256 || redactSecrets(name, token) !== name) return null;
      if (INDIRECT_NAME.test(name)) continue;
      if (op === "code.symbol") {
        const includeBody =
          pattern === DEFINITION_RES[1] || /\b(?:what does|how does|explain)\b/i.test(query.slice(match[0].length));
        return compact ? { op, name, includeBody: false, compact } : { op, name, includeBody };
      }
      return compact ? { op, name, compact } : { op, name };
    }
  }
  if (memoryRequested(query)) return null;
  if (compact) {
    // Local conversation and formatting instructions have no high-precision lookup.
    if (!CODE_WORD.test(query) && !CODE_SHAPE.test(query)) return null;
    return { op: "code.search", prompt, compact };
  }
  return { op: "code.search", prompt };
}

/** Typed requests carry only a validated identifier, identity and fixed bounds. */
export function lookupBody(repo, lookup, { topK = 3, token } = {}) {
  if (lookup.compact) topK = 1;
  if (lookup.op === "code.search") {
    const request = searchBody(repo, lookup.prompt, { topK, token });
    if (lookup.compact) request.rerank = "none";
    // Length alone can qualify a location question for a bug diagnosis.
    // The server still checks the intent and the competing definitions.
    if (
      request.rerank === PICK &&
      topK >= 2 &&
      !request.report &&
      !/[\r\n]/.test(lookup.prompt) &&
      /^(?:where|which|find|locate|show)\s/i.test(request.query)
    ) {
      request.allow_source_pick = true;
    }
    return request;
  }
  const name = String(lookup.name || "");
  const localRead = lookup.compact && lookup.op === "code.edit_context" && lookup.localRead;
  const location =
    lookup.compact && (lookup.op === "code.symbol" || localRead) && name.length <= 256 && LOCATION.test(name);
  if (localRead && !location) return null;
  if (!(location ? redactSecrets(name, token) === name : validName(name, token))) return null;
  const body = {
    org: repo.org,
    namespace: repo.namespace,
    name,
    include_lessons: false,
    consumer: "claude-code-prompt-pack",
  };
  if (lookup.traceback) {
    if (
      !lookup.compact ||
      lookup.op !== "code.edit_context" ||
      name === lookup.other ||
      !validName(lookup.other, token)
    )
      return null;
    // A single batch keeps both candidate lists together. A cut disqualifies
    // the comparison, even if both numbered bodies survived.
    return {
      org: repo.org,
      namespace: repo.namespace,
      consumer: body.consumer,
      include_lessons: false,
      names: [name, lookup.other],
      source_mode: "numbered",
      include_related_source: false,
      reply_chars: 2 * TRACE_REPLY_CHARS,
    };
  }
  if (localRead) return { ...body, source_mode: "local_read", token_budget: 600, include_related_source: false };
  if (lookup.op === "code.edit_context" && lookup.compact && validName(lookup.flowTo, token))
    return {
      ...body,
      flow_to: lookup.flowTo,
      token_budget: 900,
      include_related_source: false,
      ...(lookup.definitions ? { source_mode: "local_read" } : {}),
    };
  if (lookup.op === "code.symbol")
    return {
      ...body,
      token_budget: 600,
      include_body: !lookup.compact && lookup.includeBody === true,
      include_history: false,
      include_relationships: false,
      include_examples: false,
      uses: false,
      uses_brief: false,
      lead: false,
    };
  if (lookup.op === "code.callers") return { ...body, depth: 1, max_nodes: topK, include_ambiguous: false };
  if (lookup.op === "code.impact") return { ...body, depth: 1, per_hop_limit: topK };
  return null;
}

// "Which change / PR made X …", "when did X start …", "since which release …".
const HISTORY_RE =
  /\b(which|what)\s+(change|commit|pr|pull request|release|version)\b|\bwhen did\b|\bsince (which|what)\b|\b(introduced|regressed) (by|in)\b/i;

// The open tag of a block the request is wrapped in by a template or another tool.
const WRAPPED_OPEN_RE = /<(question|task|issue|request|query|problem)>/gi;
// A sentence that tells the agent how to work or answer, not what to look for.
const INSTRUCTION_RE =
  /\b(do not|don't|never)\s+(edit|modify|change|write|run|build)\b|\b(end|finish|format)\s+your\s+(reply|answer|response)\b|\breply\s+with\b|\bJSON\s+list\b|\bfor example\s+\[/i;

// A prompt that opens as a card of `label: value` lines, up to the value of its request
// field: an optional lead-in line that has no label and ends in a file path and a colon,
// one to twelve fields whose value is one word, as many as can be, a request label, and
// a YAML block marker when one follows the label. The file path is the line's last word; one
// that opens with `//` or has a colon before its first slash (`https:`, `user@host:`, not `C:`) is none.
const CARD_REQUEST_RE =
  /^(?:(?![ \t]*[A-Za-z_][\w-]*[ \t]*:[ \t])(?:[^\n]*[ \t])?(?!\/\/|[^ \t\n\/]{2,}:)[^ \t\n]*\/[\w.-]*\.[A-Za-z]\w*:[ \t\r]*\n)?(?:[ \t]*[A-Za-z_][\w-]*[ \t]*:[ \t]+\S+[ \t\r]*\n){1,12}[ \t]*(?:question|task|issue|request|query|problem)(?:[ _](?:statement|description|text|body))?[ \t]*:\s*(?:[|>][-+1-9]{0,2}[ \t\r]*\n\s*)?(?=\S)/i;

/** The text to search the index with: the request inside a wrapper block, or
 *  the value of the request field of a card of labelled lines, when there is
 *  one, without the sentences that only instruct the agent (how to work, how
 *  to format the answer) — their words match CI scripts and tests, not the
 *  code the request is about. A card's lead-in and other fields are not
 *  searched either: a file name there stops the index ranking definitions
 *  ahead of a file's other chunks, a word like `manual` reads as asking for
 *  documentation, and an id or a commit hash takes a search term. The
 *  headings of a filled-in form are not searched (`withoutFormLines`), unless
 *  what they leave is no request: under MIN_PROMPT_CHARS, or one word. */
export function searchQuery(prompt) {
  const body = requestBody(prompt);
  const asked = oneLine(withoutInstructions(withoutFormLines(body)));
  const q = asked.length >= MIN_PROMPT_CHARS && asked.includes(" ") ? asked : oneLine(withoutInstructions(body));
  return q.length >= MIN_PROMPT_CHARS ? q : String(prompt || "").trim();
}

const oneLine = (text) => text.replace(/\s+/g, " ").trim();

/** The request of `searchQuery` as it is written: the same sentences, each
 *  with the whitespace that follows it, so the text keeps its lines, and a
 *  form's headings with them. */
function requestText(prompt) {
  return withoutInstructions(requestBody(prompt));
}

/** The request inside a prompt: a wrapper block's text or a card's request
 *  field, when it is long enough to be one, else the prompt. */
function requestBody(prompt) {
  const p = String(prompt || "");
  const long = (text) => (text !== null && text.length >= MIN_PROMPT_CHARS ? text : null);
  return long(wrappedBlock(p)) ?? long(cardRequest(p)) ?? p;
}

/** `body` without the sentences that only instruct the agent, trimmed. */
function withoutInstructions(body) {
  const parts = body.split(/((?<=[.!?])\s+|\n{2,})/);
  let kept = "";
  for (let at = 0; at < parts.length; at += 2)
    if (!INSTRUCTION_RE.test(parts[at])) kept += parts[at] + (parts[at + 1] ?? "");
  return kept.trim();
}

// A Markdown heading line (`#` to `######`, then text), a form field left empty, and
// the line that opens or closes a fenced block.
const HEADING_LINE_RE = /^[ \t]{0,3}#{1,6}[ \t]+\S/;
const EMPTY_FIELD_RE = /^[ \t]*_No response_[ \t\r]*$/;
const FENCE_RE = /^[ \t]{0,3}(```|~~~)/;
// A text with this many heading lines is a filled-in form: a tracker's issue form
// puts one above every field.
const FORM_MIN_HEADINGS = 3;

/** `text` without the heading lines of a filled-in form and the fields left
 *  empty. A repository keeps the same headings in its issue template and in
 *  the code that writes a report for one, and the search ranks those first.
 *  A `#` line inside a fenced block is a comment of the code pasted there
 *  and stays, as does all of a text with fewer headings. */
function withoutFormLines(text) {
  const kept = [];
  let headings = 0;
  let fence = "";
  for (const line of text.split("\n")) {
    const mark = FENCE_RE.exec(line)?.[1];
    if (mark && (!fence || mark === fence)) fence = fence ? "" : mark;
    else if (!fence && HEADING_LINE_RE.test(line)) {
      headings += 1;
      continue;
    } else if (!fence && EMPTY_FIELD_RE.test(line)) continue;
    kept.push(line);
  }
  return headings >= FORM_MIN_HEADINGS ? kept.join("\n") : text;
}

// The most of a request sent beside the query: the server reads no more of one.
export const REPORT_MAX_CHARS = 20000;

/** The `report` field of the per-prompt code.search, or none: the request with
 *  its lines, redacted, when it has more lines or characters than the query
 *  (one line that stops at 2,000 characters). The index reads the definitions a
 *  text names from it: a pasted traceback is read by its lines and prints its
 *  innermost frame last, so the query alone gives the index no frame, or the
 *  outermost ones. The search itself reads the query. After a pick that said
 *  `high`, the call that writes the cause sentence reads it as sent, and sends
 *  up to 6,000 characters of it to the pick model. */
function requestReport(prompt, token) {
  const text = requestText(prompt);
  const query = oneLine(text);
  if (query.length < MIN_PROMPT_CHARS || (query.length <= 2000 && !text.includes("\n"))) return {};
  return { report: redactHead(text, REPORT_MAX_CHARS, token).slice(0, REPORT_MAX_CHARS) };
}

/** The trimmed text of the first wrapper block that has a close tag, or null.
 *  Each tag name's close is searched for once, so an unclosed tag costs one pass. */
function wrappedBlock(p) {
  const unclosed = new Set();
  for (const open of p.matchAll(WRAPPED_OPEN_RE)) {
    const name = open[1].toLowerCase();
    if (unclosed.has(name)) continue;
    const start = open.index + open[0].length;
    const closeRe = new RegExp(`</${name}>`, "gi");
    closeRe.lastIndex = start;
    const close = closeRe.exec(p);
    if (close) return p.slice(start, close.index).trim();
    unclosed.add(name);
  }
  return null;
}

// A value that is one quoted scalar: the quote that opens it closes it at the end, and
// inside it a double quote is escaped and a single quote is doubled.
const QUOTED_VALUE_RE = /^(?:"(?:[^"\\]|\\.)*"|'(?:[^']|'')*')$/s;

/** The trimmed value of the request field of a prompt that opens as a card of
 *  labelled lines, to the end of the prompt and without the quotes around it,
 *  or null. */
function cardRequest(p) {
  const head = p.trimStart();
  const open = CARD_REQUEST_RE.exec(head);
  if (!open) return null;
  const value = head.slice(open[0].length).trim();
  return QUOTED_VALUE_RE.test(value) ? value.slice(1, -1).trim() : value;
}

/** The query of the per-prompt code.search: the request in one line, redacted,
 *  2,000 characters at most. */
const promptQuery = (prompt, token) => redactHead(searchQuery(prompt), 2000, token).slice(0, 2000);

/** Body for the per-prompt code.search. The query is redacted: code.search
 *  keeps it in loom.code_search_trace. The request names no model-backed leg,
 *  and no reranker but the listwise pick for a query that reads as a bug
 *  report (`issueShaped`). So a prompt starts no model call but the query's
 *  embedding, that pick and, after a pick that said `high`, the pick model's
 *  second call for the cause sentence, whatever the deployment's defaults name
 *  (LOOM_CODE_SEARCH_RERANK_DEFAULT, a HyDE or concept-expansion model), and
 *  the pick and its sentence only where the deployment names a pick model
 *  (LOOM_CODE_SEARCH_PICK_MODEL): elsewhere the server ranks as for "none". */
export function searchBody(repo, prompt, { topK = 3, token } = {}) {
  const query = promptQuery(prompt, token);
  return {
    org: repo.org,
    namespace: repo.namespace,
    query,
    ...requestReport(prompt, token),
    top_k: topK,
    token_budget: 600,
    bodies: "none",
    annotate: false,
    // the pointers are all this hook renders; the pre-edit hook serves the files' memories
    include_lessons: false,
    rerank: issueShaped(query) ? PICK : "none",
    llm_legs: "none",
    consumer: "claude-code-prompt-pack",
  };
}

// The listwise pick: the server's pick model chooses the pointers among its ranked
// results and says how sure it is (`pick_confidence`). After a pick it is confident of
// it states the cause in one sentence (`pick_cause`).
export const PICK = "builtin:pick";
// The most pointers a picked answer sends, whatever `topK` asks for: the model orders its
// picks most likely first, and a session reads every pointer again on each later request.
export const PICK_CAP = 3;
// The longest cause sentence printed, in characters (code points, as the server counts
// them): the server's own cap on what it serves. A longer one is not that sentence, and
// none is cut to fit.
export const CAUSE_MAX_CHARS = 600;
// The server's reading of a bug report, the only query it runs the pick for: twelve
// words or more, or a word that starts like one of these
// (tests/fixtures/search-intent.json holds both sides to one rule).
export const ISSUE_MIN_WORDS = 12;
export const ISSUE_WORD_PREFIXES = [
  "error",
  "exception",
  "stack",
  "trace",
  "backtrace",
  "segfault",
  "sigsegv",
  "crash",
  "abort",
  "assert",
  "fail",
  "bug",
  "wrong",
  "incorrect",
  "unexpected",
  "regression",
  "hang",
  "leak",
  "timeout",
  "corrupt",
  "logical_error",
  "cannot",
  "panic",
  "broken",
];

/** Whether the server reads `query` as a bug report. */
export function issueShaped(query) {
  const q = String(query || "").trim();
  if (!q.includes(" ")) return false;
  if (q.split(/\s+/).length >= ISSUE_MIN_WORDS) return true;
  return (q.toLowerCase().match(/[a-z_]+/g) || []).some((word) =>
    ISSUE_WORD_PREFIXES.some((prefix) => word.startsWith(prefix)),
  );
}

/** Whether a prompt's lookup (`codeLookup`) asks for the listwise pick: a search
 *  not marked `compact` whose query reads as a bug report. It reads the lookup
 *  alone, so the hook knows the prompt's bound before it looks the repository
 *  up. The pointer hook marks every lookup under LOOM_PROMPT_PLAN=compact, so
 *  none asks for the pick there. */
export const pickAsked = (lookup, token) =>
  !lookup?.compact && lookup?.op === "code.search" && issueShaped(promptQuery(lookup.prompt, token));

// The server's bounds on `deadline_ms` (tests/fixtures/search-intent.json holds both
// sides to them). It reads 1 to 199 as the smaller, 0 as no deadline, and refuses a
// negative one and one over the larger.
export const DEADLINE_MIN_MS = 200;
export const DEADLINE_MAX_MS = 60000;
// What the deadline leaves of the prompt's bound for the page and the network.
export const DEADLINE_MARGIN_MS = 300;

/** The `deadline_ms` of a search the pick is asked for, with `left` ms of the
 *  prompt's bound left when it is sent: `left` less the margin, inside the
 *  server's bounds. The floor is what bounds a search sent with the margin or
 *  less left, where the difference is zero or negative. */
export const pickDeadline = (left) =>
  Math.min(DEADLINE_MAX_MS, Math.max(DEADLINE_MIN_MS, Math.round(left) - DEADLINE_MARGIN_MS));

/** Gate on the index's own verdict, not on the caller's optimism: the answer
 *  it labels low-risk (`retrieval_risk`, banded by the deployment's own
 *  settings), or `minConfidence` when the caller names one. Low risk says the
 *  index probably holds code about the prompt: a prompt about another
 *  repository usually reads medium or high, and about one in five still read
 *  low. It does not say the pointers are the right ones: a file to change was
 *  among the first three for about two prompts in three. A search with no
 *  semantic leg (no embedding model, a failed leg) reads medium. The model
 *  re-reads the pointers on every later request, so a medium or high risk
 *  sends none.
 *
 *  A `picked` answer (the pick model said `high` or `medium` of it) is not
 *  held to the label. The label bands the scores of the search, which ran
 *  before any model read the candidates; the pick model read them against
 *  the prompt, so its word is the later reading and the one that has seen
 *  more. An abstention and a `minConfidence` the caller names hold for a
 *  picked answer as for any other. What an answer that passes on the word
 *  alone sends is cut to what the word is about (`pointerBlock`). */
export function accept(res, minConfidence = null, picked = false) {
  if (!res || res.abstain) return false;
  if (!Array.isArray(res.results) || !res.results.length) return false;
  if (minConfidence === null) return picked || res.retrieval_risk === "low";
  return Number(res.retrieval_confidence || 0) >= minConfidence;
}

// Source the hook holds to definitions: the general-purpose languages whose
// functions and classes the index chunks one by one. There a `function`, a
// `class_skeleton` and the `symbol` an exact-name search returns name a place
// to edit; the `file_header` (leading comments and imports) and `other`
// (module-level code) do not. For a query that asks for tests `other` counts
// too: the index chunks a pytest fixture and a CI definition written as
// assignments as `other`, on paths (`conftest.py`, `ci/`) that are not test
// paths, and its ranking applies no kind prior to such a query for that
// reason. So does the `other` a picked answer puts first (`isPlace`). A unit
// of any other file but the C#, PHP, Kotlin, Swift and Scala source below is
// that file's content and counts whatever its kind: a line window of a file
// the index reads as text, a notebook's cells, a component's template, a
// schema, a shell script, configuration.
const DEFINITION_KINDS = new Set(["function", "class_skeleton", "symbol"]);
const DEFINITION_SOURCE_RE =
  /\.(?:py|pyi|pyw|c|cc|cpp|cxx|h|hpp|hxx|ipp|inl|ts|tsx|mts|cts|js|jsx|mjs|cjs|go|rs|java)$/i;
// C#, PHP, Kotlin, Swift and Scala source: the `file_header` (leading
// comments, imports and usings, a package or namespace line) is no place, and
// every other unit is. These languages' lanes write a `function` per bodied
// member and no `class_skeleton`, so the lines between members (a class's
// head, its fields, constants and properties) are `other`, as top-level code
// is. A file indexed as text (by a server without the lane, or before it and
// not re-read since) is line windows, all `other`, with no header.
const LANE_SOURCE_RE = /\.(?:cs|php|kt|kts|swift|scala|sc)$/i;
// Only TypeScript files count by their test-d/ directory. Check the
// directory and extension once each, even with repeated components.
const TEST_PATH_RE =
  /(?:^|\/)(?:tests?|__tests__|specs?|test[-_]?data)\/|(?:^|\/)(?:g?test_[^/]+|[^/]+[_-]test|[^/]+\.(?:test|spec)|[^/]*Tests?)\.\w+$|[.](?:(?:test|spec)-d[.][cm]?[jt]sx?|test-prop[.]ts)$|^(?=(?:.*\/)?test-d\/).*[.](?:[cm]?ts|tsx)$/;
// HTML outside a published documentation tree can be a template or an application page.
// CHANGES, HISTORY and NEWS are case sensitive because bin/history can be a script.
const DOCUMENT_RES = [
  /\.(?:md|mdx|markdown|rst|adoc)$/i,
  /(?:^|\/)(?:_site|_build\/(?:dir)?html)\/.+\.html?$/i,
  /(?:^|\/)(?:CHANGES|HISTORY|NEWS)(?:\.txt)?$/,
  /(?:^|\/)(?:changelog|release[-_]?notes|readme)(?:\.txt)?$/i,
  /(?:^|\/)(?:docs?|documentation)\/(?:.*\/)?(?!(?:requirements|constraints)[^/]*$|CMakeLists\.txt$)[^/]+\.txt$/i,
];
// Other files a fix is not made in: a Python migration file named by its
// number, a C or C++ file of a library directory under an `external`
// directory at any depth, and at the top of a repository its `extern` and
// `release` directories, its packaging scripts and `pyproject.toml`. A
// framework's migration code (`migrations/state.py`), a migration written by
// hand in SQL or another language and any other file under an `external`
// directory (`src/external/billing/client.py`) are source.
const NOT_SOURCE_RES = [
  /(?:^|\/)(?:migrations\/\d[^/]*\.py|external\/[^/]+\/.*\.(?:c|cc|cpp|cxx|h|hpp|hxx|ipp|inl))$/,
  /^(?:(?:extern|release)\/|(?:(?:setup|fabfile|noxfile)\.py|pyproject\.toml)$)/,
];

// The index ranks tests first for a query that holds one of these words. The
// hook reads the query the same way, so it keeps the tests the index ranked on
// purpose (tests/fixtures/search-intent.json holds both sides to one rule).
export const TEST_WORDS = new Set([
  "test",
  "tests",
  "testing",
  "pytest",
  "fixture",
  "fixtures",
  "integration",
  "stateless",
  "regression",
  "flaky",
  "harness",
  "suite",
  "ci",
  "workflow",
  "workflows",
  "praktika",
  "runner",
  "pipeline",
]);
// The index lifts its penalty on documents for a query that holds one of
// these words, so the documents it ranks first are there on purpose and the
// hook keeps them (the same fixture holds both sides to one rule).
export const DOC_WORDS = new Set([
  "doc",
  "docs",
  "documentation",
  "documented",
  "readme",
  "changelog",
  "release",
  "releases",
  "guide",
  "tutorial",
  "manual",
]);
// A query of more lexemes than this is an issue body, and only its opening
// can ask for tests or documentation: the server's
// `code_search_query_max_tokens` default and its intent head.
export const LONG_QUERY_LEXEMES = 48;
export const INTENT_HEAD_LEXEMES = 16;
const CAMEL_RE = /[A-Z]+(?![a-z])|[A-Z][a-z0-9]*|[a-z0-9]+/g;

/** The index's lexemes of a query: each identifier, then its snake_case,
 *  camelCase and letter-digit parts when it has several, lowercased, two
 *  characters or more, in first-seen order. */
function lexemes(query) {
  const seen = new Set();
  const add = (token) => token.length >= 2 && seen.add(token.toLowerCase());
  for (const ident of String(query || "").match(/[A-Za-z0-9_]+/g) || []) {
    add(ident);
    const parts = ident
      .split("_")
      .flatMap((piece) => piece.match(CAMEL_RE) || [])
      .flatMap((token) => token.match(/[A-Za-z]+|[0-9]+/g) || []);
    if (parts.length > 1) parts.forEach(add);
  }
  return [...seen];
}

const CI_REPORT =
  /^(?:\[ci(?= (?:crash|error|failure)\][ \t]+\S)|(?=[^.!?\r\n]*\blocally,? (?:but|yet) )[^.!?\r\n]*\b(?:in|on) ci(?=[.!][ \t]+(?:how|what|when|where|which|why)\b))/i;
const CI_TOPIC =
  /^_*(?:(?:re|unit|doc|py|g|conf|server|client)?test|(?:ci|jobs?|builds?|stages?|steps?|actions?|checks?|logs?|runners?|pipelines?|suites?|harness(?:es)?|workflows?|specs?|assertions?|mocks?|coverage|jest|vitest|mocha|junit|rspec|cypress|playwright|e2e)_*$)/;

/** The lexemes of `query` that can say what it asks for. */
function intentLexemes(query) {
  const all = lexemes(query);
  if (all.length > LONG_QUERY_LEXEMES) return all.slice(0, INTENT_HEAD_LEXEMES);
  const report = all.includes("ci") && CI_REPORT.exec(query);
  if (report) {
    const end = report[0].length;
    const rest = lexemes(query.slice(0, end - 2) + query.slice(end));
    if (!rest.some((word) => CI_TOPIC.test(word))) return all.filter((word) => word !== "ci");
  }
  return all;
}

/** Whether the index reads `query` as asking for tests. */
export function asksForTests(query) {
  return intentLexemes(query).some((word) => TEST_WORDS.has(word));
}

/** Whether the index reads `query` as asking for documentation. */
export function asksForDocs(query) {
  return intentLexemes(query).some((word) => DOC_WORDS.has(word));
}

const escapeRe = (text) => text.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");

/** Whether `text` names a unit's definition: the last segment of its name,
 *  four characters or more, is a whole word of the text. A shorter name is a
 *  word of too many prompts. */
function namesDefinition(text, unit, minimum = 4) {
  const name = String(unit.symbol || "")
    .split(/::|\./)
    .pop();
  return name.length >= minimum && new RegExp(`(?<![A-Za-z0-9_])${escapeRe(name)}(?![A-Za-z0-9_])`).test(text);
}

/** Whether `text` names the file at `path`, as the path spells it: by the
 *  path or a tail of two or more of its segments, by its base name after
 *  `./`, or by a bare base name that has an extension. A tail names the file
 *  under any directory (`other/howto/retry.rst` names `docs/howto/retry.rst`):
 *  a checkout prefix cannot be told from another directory. Before a bare
 *  base name no directory stands: a path of another directory that ends in
 *  the same name names another file. A base name with no extension
 *  (`CHANGES`) is a word of too many prompts. */
function namesFile(text, path) {
  const has = (before, name) => new RegExp(`(?<![${before}])${name}(?![A-Za-z0-9_/-]|\\.[A-Za-z0-9_])`).test(text);
  const segments = path.split("/");
  for (let first = 0; first < segments.length - 1; first++)
    if (has("A-Za-z0-9_.-", escapeRe(segments.slice(first).join("/")))) return true;
  const base = segments.at(-1);
  return has("A-Za-z0-9_./-", `\\./${escapeRe(base)}`) || (base.includes(".") && has("A-Za-z0-9_./-", escapeRe(base)));
}

/** Whether a unit of a search answer passes the place test. A test passes
 *  when the query asks for tests (`asks.tests`), whatever it is, or when
 *  `text` names its file; a document (`DOCUMENT_RES`) when the query asks for
 *  documentation (`asks.docs`) or `text` names it; any other file a fix is
 *  not made in (`NOT_SOURCE_RES`) only when `text` names it. In source the
 *  hook holds to definitions a place is a definition, whatever names the
 *  file: not a file's preamble and, unless the query asks for tests, not its
 *  module-level code. In C#, PHP, Kotlin, Swift and Scala source a place is
 *  any unit but the file's preamble (`LANE_SOURCE_RE`).
 *
 *  `firstPick` says the unit is the first result of a picked answer. There
 *  `other` is a place as a definition is: module-level code, the lines of a
 *  class outside its methods, a window of a file the index could not parse.
 *  The rule on definitions is for an answer no model has read. The pick
 *  model's candidates hold such units, and it read the request against them
 *  before it put this one first; a fix can be made outside any definition,
 *  in a setting or a class attribute. The rules on the path hold for that
 *  unit, and a file's preamble is no place there either. */
function isPlace(unit, asks, text, firstPick) {
  const path = String(unit.path || "");
  if (!path) return false;
  const named = namesFile(text, path);
  const matches = (patterns) => patterns.some((pattern) => pattern.test(path));
  if (TEST_PATH_RE.test(path)) {
    if (asks.tests) return true;
    if (!named) return false;
  } else if (!named && ((matches(DOCUMENT_RES) && !asks.docs) || matches(NOT_SOURCE_RES))) return false;
  if (DEFINITION_KINDS.has(unit.kind)) return true;
  if (LANE_SOURCE_RE.test(path)) return unit.kind !== "file_header";
  if (!DEFINITION_SOURCE_RE.test(path)) return true;
  return (asks.tests || firstPick) && unit.kind === "other";
}

const firstLine = (unit) => Number(unit.start_line || 0);
const lastLine = (unit) => Math.max(Number(unit.end_line || 0), firstLine(unit));
const lineCount = (unit) => lastLine(unit) - firstLine(unit) + 1;
/** Whether the range of `inner` lies inside the range of `outer`, in one file. */
const within = (inner, outer) =>
  inner.path === outer.path && firstLine(outer) <= firstLine(inner) && lastLine(inner) <= lastLine(outer);

// A range of more lines than this is pointed at by its first line, the
// definition's signature, and its length: a pointed range is read whole, and
// the answer does not say which part of a long definition matched. Where the
// answer also holds a definition inside the range, that is the part.
export const LONG_RANGE_LINES = 200;

/**
 * The pointers a search answer sends: the units that pass the place test
 * (`isPlace`), at most `cap`, and no range inside another. The model re-reads
 * the pointers on every later request, so a unit that fails the test is not
 * carried by one that passes. The test reads a unit's path and kind: it does
 * not say the fix is made there, and no rule here drops an answer that holds
 * only other places.
 *
 * The first-ranked result's file leads: the highest-ranked of the pointers
 * in that file is listed first, also when the unit sent for it ranks below
 * another file's (a class sent as a method, a first result that is no place).
 * The others keep rank order, as all do when that file has no pointer.
 *
 * A range and the ranges inside it (a class and its own methods) send one
 * pointer, chosen in two steps:
 * 1. The names (`byName`): each innermost definition inside the range that
 *    `text` names; else the range when `text` names it; else what ranks
 *    first of the range and the ranges inside it.
 * 2. The length (`byLength`): what step 1 chose, when it is over
 *    `LONG_RANGE_LINES` and the answer holds a range inside it, gives way to
 *    the first-ranked of those, and that one in turn. So a long class the
 *    prompt names is sent as the method the search matched inside it, named
 *    or not.
 *
 * `query` is the text the search was asked with (it says whether tests or
 * documentation were asked for) and `text` the prompt (it says what is named:
 * a mention anywhere in it counts, also in a sentence that tells the agent
 * what not to edit and in a pasted traceback). A `picked` answer (the pick
 * model said `high` or `medium` of it) is its first `cap` results, and its
 * first result decides: when that is no place nothing is sent, and no result
 * below the first `cap` is. Those results open with the model's picks, and
 * where it picked fewer than `cap` the search's own ranking follows them:
 * the caller sets `cap` by what admits the answer. `high` is the model's
 * word about that first result. `medium` says only that one of the picks
 * probably is the place: it is held to the same rule by choice, one rule for
 * both words.
 */
export function places(res, { query, text = query, cap = 3, picked = false } = {}) {
  const asks = { tests: asksForTests(query), docs: asksForDocs(query) };
  const prompt = String(text || "");
  const results = (res?.results || []).slice(0, picked ? cap : undefined);
  // Of a picked answer the reply proves one unit a pick, the first: it marks none below it.
  const place = (unit) => isPlace(unit, asks, prompt, picked && unit === results[0]);
  if (picked && results.length && !place(results[0])) return [];
  const seen = new Set();
  const ranked = results.filter((unit) => {
    const pointer = pointerOf(unit);
    if (seen.has(pointer) || !place(unit)) return false;
    seen.add(pointer);
    return true;
  });
  const named = (unit) => namesDefinition(prompt, unit);
  const inside = (unit) => ranked.filter((other) => other !== unit && within(other, unit));
  const byName = (unit) => {
    const inner = inside(unit);
    const innermost = inner.filter(
      (one) => named(one) && !inner.some((other) => other !== one && named(other) && within(other, one)),
    );
    if (innermost.length) return innermost;
    return [named(unit) ? unit : ranked.find((other) => other === unit || inner.includes(other))];
  };
  const byLength = (unit) => {
    const inner = inside(unit);
    return inner.length && lineCount(unit) > LONG_RANGE_LINES ? byLength(inner[0]) : unit;
  };
  const outermost = ranked.filter((unit) => !ranked.some((other) => other !== unit && within(unit, other)));
  const sent = new Set(outermost.flatMap(byName).map(byLength));
  // No range inside another: two ranges that overlap without one holding the other can each choose a unit inside both.
  const apart = (unit) => ![...sent].some((other) => other !== unit && within(unit, other));
  const chosen = ranked.filter((unit) => sent.has(unit) && apart(unit));
  const lead = chosen.find((unit) => unit.path === results[0].path);
  return (lead ? [lead, ...chosen.filter((unit) => unit !== lead)] : chosen).slice(0, cap);
}

export function pointerOf(unit) {
  const s = Number(unit.start_line || 0);
  const e = Number(unit.end_line || 0);
  return e > s ? `${unit.path}:${s}-${e}` : `${unit.path}:${s}`;
}

/**
 * Render at most `cap` distinct pointers from this response.
 * Later prompts may need fresh evidence at the same indexed span.
 * The pointers are candidates: the text never tells the model to stop looking.
 * `cause`, when there is one, is printed under them as a last line. A model wrote it from
 * indexed code and the prompt, and nothing checked it: the line says so, so the session
 * reads it as a candidate, as it reads the pointers.
 */
export function renderPack(res, { cap = 3, header, cause = "" } = {}) {
  const seenSet = new Set();
  const lines = [];
  for (const u of res.results || []) {
    const ptr = pointerOf(u);
    if (!u.path || seenSet.has(ptr)) continue;
    seenSet.add(ptr);
    const length = lineCount(u);
    const long = length > LONG_RANGE_LINES;
    const sym = u.symbol ? ` ${u.symbol}` : "";
    const sig = u.signature ? ` — ${String(u.signature).slice(0, 80)}` : "";
    lines.push(`- ${long ? `${u.path}:${firstLine(u)}` : ptr}${sym}${long ? ` (${length} lines)` : ""}${sig}`);
    if (lines.length >= cap) break;
  }
  if (!lines.length) return { text: "" };
  // The default lead opens with a prefix the server knows as Loom's own words. It
  // carries no confidence: that number says the index holds an answer, not that
  // these pointers are it.
  const lead =
    header || "Loom index pointers for this prompt, candidates: Read a line range to check one, search if none fits:";
  if (cause) lines.push(`Cause (a candidate a model wrote from the indexed code, not checked): ${cause}`);
  return { text: `${lead}\n${lines.join("\n")}` };
}

// Compact search ordinarily asks for one candidate. A verified read
// can move the second ahead only when both would be independent places.
// Scale the five percent penalty by the fraction of distinct lines seen.
function compactChoice(body, res, prompt, overlap) {
  const [first, next] = res.results;
  const revision = res.as_of;
  if (
    !first ||
    !next ||
    res.route !== "hybrid" ||
    res.pick_confidence ||
    res.partial ||
    res.epistemic === "partial" ||
    revision?.commit !== overlap.commit ||
    revision.stale ||
    revision.memo_stale ||
    revision.page_stale ||
    (revision.memo_commit != null && revision.memo_commit !== overlap.commit) ||
    (revision.page_commit != null && revision.page_commit !== overlap.commit)
  )
    return first;
  for (const unit of [first, next]) {
    if (
      !Number.isFinite(unit.score) ||
      unit.score <= 0 ||
      !Number.isSafeInteger(unit.start_line) ||
      !Number.isSafeInteger(unit.end_line) ||
      unit.start_line < 1 ||
      unit.end_line < unit.start_line ||
      typeof unit.path !== "string" ||
      !unit.path ||
      namesDefinition(prompt, unit, 1) ||
      namesFile(prompt, unit.path)
    )
      return first;
  }
  if (places({ results: [first, next] }, { query: body.query, text: prompt, cap: 2 }).length !== 2) return first;
  const adjusted = (unit) => {
    let count = 0;
    for (const n of overlap.spans.get(unit.path) || []) {
      if (n >= unit.start_line && n <= unit.end_line) count++;
    }
    return unit.score * (1 - (0.05 * count) / lineCount(unit));
  };
  return next.score <= first.score && adjusted(next) > adjusted(first) ? next : first;
}

/**
 * The pointer block of a search answer for the prompt: `pointers`, the units
 * sent (none unless the answer passes the gates, then its places to edit),
 * and `text`, the block that lists them, "" for none. A file or a definition
 * is named by the whole prompt, not only by the request the search was asked
 * with.
 *
 * The pick model's word (`pick_confidence`) says how the answer is read.
 * `high` (it is confident of its first pick) or `medium` (one of its picks
 * probably is the place): the model put its picks first, and the answer is
 * sent under the picked rules of `places`. Where the index's risk label, or
 * the confidence the caller names, admits the answer (`accept`), that is at
 * most its first `PICK_CAP` results. Where the label holds it back, the
 * model's word alone admits it, and it sends its first result only: the
 * server serves the picks first and the rest of its ranking after them, no
 * field of the reply names their count and no unit is marked as a pick, and
 * the first result is the one the reply proves a pick (the server clears the
 * word on a page that opens with another unit). The count in the
 * `score_explanation` text is taken before the server's per-symbol pass and
 * its `top_k` cut, so it does not say which units of the page are picks.
 * `low` (probably none of its picks is the place): none is
 * sent. No word, which is any other value: the answer as served, under the
 * plain rules. That is an answer no pick was asked for, a deployment with no
 * pick model, a call the server skipped, cut at the request's deadline or
 * lost, a call its inference gateway refused for the caller, and a page
 * whose first unit is not the pick's first.
 *
 * Beside `high` the server may answer one sentence that states the cause
 * (`pick_cause`): its pick model wrote it from the request and the code of
 * the first picks, without sight of a fix. It is the last line of the block,
 * on one line under a label that calls it an unchecked candidate (`renderPack`),
 * and only of a block built from a `high` answer: no sentence, a
 * server that sends none, one longer than `CAUSE_MAX_CHARS` and any other
 * word leave the block as it is.
 */
export function pointerBlock(body, res, prompt, { topK = 3, minConfidence = null, overlap } = {}) {
  const word = res?.pick_confidence;
  const picked = word === "high" || word === "medium";
  // the label holds the answer back: where it is sent, the model's word alone admits it
  const onWord = picked && !accept(res, minConfidence);
  const cap = picked ? Math.min(topK, onWord ? 1 : PICK_CAP) : topK;
  if (overlap && topK === 1 && accept(res, minConfidence, picked)) {
    res = { ...res, results: [compactChoice(body, res, prompt, overlap)] };
  }
  // A source pick carries no model confidence. Apply the usual checks
  // only to the supported definitions, leaving the rest of the page out.
  const n = res?.retrieval_work?.source_picks;
  if (!word && body?.allow_source_pick === true && n === 2) {
    const head = res.results?.slice(0, n);
    // Keep the rest of the page if the hook hides both definitions.
    if (
      head?.length &&
      head.every((unit) => unit.path === head[0].path) &&
      head.some((unit) => isPlace(unit, { tests: false, docs: false }, prompt, false))
    ) {
      res = { ...res, results: head };
    }
  }
  const pointers =
    accept(res, minConfidence, picked) && word !== "low"
      ? places(res, { query: body.query, text: prompt, cap, picked })
      : [];
  // A server that ignores the request option can still return a sentence.
  const said =
    !body?.omit_pick_cause && word === "high" && typeof res.pick_cause === "string" ? oneLine(res.pick_cause) : "";
  const cause = [...said].length <= CAUSE_MAX_CHARS ? said : "";
  return { pointers, text: renderPack({ results: pointers }, { cap: pointers.length, cause }).text };
}

/**
 * The file a prompt's test line is about, or "": the path of the first of
 * the pointers sent (`places`) whose definition the prompt names, when that
 * path is Python source outside the tests. A pointer with no definition, or
 * one the prompt does not name, is a candidate the index ranked and says
 * nothing about which file the prompt is about; the first named one decides,
 * so a later pointer is not tried.
 */
export function checkPointer(pointers, prompt) {
  const text = String(prompt || "");
  const named = (pointers || []).find((unit) => namesDefinition(text, unit));
  const path = String(named?.path || "");
  return /\.py$/.test(path) && !TEST_PATH_RE.test(path) ? path : "";
}

function flowNames(symbol, token) {
  const { name, path } = symbol;
  if (typeof name !== "string" || name.length > 512) return [];
  const parts = name.split("::");
  if (parts[0].startsWith("/")) {
    if (parts[0] !== "/" + path || path.includes("/") || !path.endsWith(".py")) return [];
    parts[0] = path.slice(0, -3);
  }
  if (!parts.every((p) => validName(p, token))) return [];
  const forms = [parts.join("::")];
  if (path.endsWith(".py") && parts.length > 1) {
    forms.push(parts.join("."));
    // The package initializer is implicit only at module scope.
    if (path.endsWith("/__init__.py") && parts[0].endsWith(".__init__")) {
      forms.push([parts[0].slice(0, -9), ...parts.slice(1)].join("."));
    }
  }
  return forms;
}

// Check a narrow subset of Python. A continued statement or a multiline
// string can make text that looks like a raise part of another expression.
function physicalLines(unit, name) {
  if (typeof unit.body !== "string" || unit.body.length > TRACE_REPLY_CHARS || /'''|"""/u.test(unit.body)) return null;
  const lines = unit.body.replaceAll("\r\n", "\n").replace(/\n$/, "").split("\n");
  if (lines.length !== unit.end_line - unit.start_line + 1 || lines.length < 2 || lines.length > 256) return null;
  const closing = { "(": ")", "[": "]", "{": "}" };
  let indent = "";
  let statement = false;
  for (const [i, numbered] of lines.entries()) {
    const prefix = unit.start_line + i + "\t";
    if (!numbered.startsWith(prefix) || numbered.length > 2048 || /[\r\f\v]/u.test(numbered)) return null;
    const line = numbered.slice(prefix.length).replace(/[ \t]+$/u, "");
    const code = line.replace(/"[^"\\]*"|'[^'\\]*'|#.*$/gu, "");
    if (/['"\\]/u.test(code)) return null;
    const stack = [];
    for (const c of code) {
      if (closing[c]) stack.push(closing[c]);
      if (")]}".includes(c) && stack.pop() !== c) return null;
    }
    if (stack.length) return null;
    if (!i) {
      const opening = /^([ \t]*)(?:async +)?def +(\w+)[ \t]*\(.*\)(?: *-> *[^:]+)?: *$/u.exec(code);
      if (!opening || opening[2] !== name) return null;
      indent = opening[1];
    } else if (code.trim()) {
      if (
        !line.startsWith(indent) ||
        !/^[ \t]/.test(line.slice(indent.length)) ||
        /^\s*(?:async\s+)?(?:def|class)\b/.test(code)
      )
        return null;
      statement = true;
    }
    lines[i] = line;
  }
  return statement ? lines : null;
}

export function tracebackEvidence({ name, traceback }, reply, repo, token) {
  const unit = reply?.definitions?.[0];
  const state = reply?.as_of;
  if (
    !unit ||
    !Array.isArray(reply.definitions) ||
    reply.definitions.length !== 1 ||
    reply.ambiguous ||
    reply.candidates?.length ||
    reply.resolved_by ||
    reply.abstain ||
    reply.partial ||
    reply.truncated ||
    reply.coverage?.complete === false ||
    reply.set_changed ||
    reply.degraded ||
    reply.stale ||
    reply.overlay ||
    reply.epistemic === "partial" ||
    reply.ignored_args?.length ||
    reply.next_cursor ||
    reply.cut != null ||
    !repo.asOf ||
    repo.status?.fetch_overdue ||
    (repo.status?.git_head && repo.status.git_head !== repo.asOf) ||
    state?.stale ||
    state?.memo_stale ||
    state?.page_stale ||
    state?.page_fallback ||
    state?.lag_commits ||
    state?.failing_tiers?.length ||
    (state?.status && state.status !== "fresh") ||
    (state?.commit && state.commit !== repo.asOf) ||
    (unit.indexed_commit && unit.indexed_commit !== repo.asOf) ||
    (unit.namespace && unit.namespace !== repo.namespace) ||
    unit.kind !== "symbol" ||
    !["treesitter", "scip"].includes(unit.tier) ||
    typeof unit.unit_id !== "string" ||
    !unit.unit_id ||
    unit.elided !== false ||
    unit.truncated ||
    (unit.granularity && unit.granularity !== "unit") ||
    unit.next ||
    typeof unit.path !== "string" ||
    unit.path.length > 256 ||
    !unit.path.endsWith(".py") ||
    !Number.isSafeInteger(unit.start_line) ||
    !Number.isSafeInteger(unit.end_line) ||
    !LOCATION.test(unit.path + ":" + unit.start_line) ||
    redactSecrets(unit.path, token) !== unit.path
  )
    return null;
  const module = unit.path.slice(0, -3).replaceAll("/", ".");
  const [qualified] = flowNames({ path: unit.path, name: unit.symbol }, token);
  if (!qualified?.startsWith(module + "::") || !qualified.endsWith("::" + name)) return null;
  const lines = physicalLines(unit, name);
  if (!lines) return null;
  const line = lines[traceback.line - unit.start_line] ?? "";
  const literal = /^[ \t]+raise[ \t]+(.+)$/u.exec(line);
  const error = literal && EXCEPTION.exec(literal[1]);
  if (!error && /\braise\b/u.test(line)) return null;
  const matches = error?.[1] === traceback.kind && error[3] === traceback.message;
  return { id: unit.unit_id, path: unit.path, name, matches };
}

function tracebackLocation(lookup, response, repo, token) {
  const units = response?.definitions;
  const targets = response?.edit_targets;
  if (
    !Array.isArray(units) ||
    units.length !== 2 ||
    !Array.isArray(targets) ||
    targets.length !== 2 ||
    response.names_not_read?.length ||
    response.names_not_listed
  )
    return null;
  const names = [lookup.name, lookup.other];
  const matches = [];
  const indices = new Set();
  for (const [i, target] of targets.entries()) {
    const ids = target?.definition_indices;
    if (
      target?.name !== names[i] ||
      target?.status !== "resolved" ||
      target?.picked_by ||
      target?.resolved_by ||
      target?.ambiguous ||
      target?.candidates?.length ||
      target?.truncated ||
      target?.partial ||
      !Array.isArray(ids) ||
      ids.length !== 1 ||
      ![0, 1].includes(ids[0]) ||
      indices.has(ids[0])
    )
      return null;
    indices.add(ids[0]);
    const evidence = tracebackEvidence(
      { ...lookup, name: names[i] },
      { ...response, definitions: [units[ids[0]]] },
      repo,
      token,
    );
    if (!evidence) return null;
    matches.push(evidence);
  }
  const [first, second] = matches;
  if (first.id === second.id || first.path === second.path || first.matches === second.matches) return null;
  const hit = first.matches ? first : second;
  return { name: hit.name, path: hit.path, line: lookup.traceback.line };
}

export function tracebackText(lookup, response, repo, token) {
  const location = tracebackLocation(lookup, response, repo, token);
  if (!location) return "";
  return (
    "Loom numbered source. One of two definitions matches this exception at the reported line.\n" +
    JSON.stringify(location)
  );
}

const FLOW_REVISION = /^(?!0{40}$)[a-f0-9]{40}$/u;

function currentFlowEvidence(part, repo) {
  return (
    part &&
    typeof part === "object" &&
    !Array.isArray(part) &&
    (part.org === undefined || part.org === repo.org) &&
    (part.namespace === undefined || part.namespace === repo.namespace) &&
    (part.repo === undefined || part.repo === repo.repo) &&
    (part.branch === undefined || part.branch === repo.branch) &&
    (part.head === undefined || part.head === repo.asOf) &&
    (part.epistemic === undefined || part.epistemic === "lower_bound") &&
    !part.ambiguous &&
    !part.abstain &&
    !part.partial &&
    !part.truncated &&
    !part.degraded &&
    !part.candidates?.length &&
    !part.overlay &&
    !part.overlay_head_sha &&
    !part.overlay_note &&
    !part.stale &&
    !part.stale_reason &&
    !part.memo_stale &&
    !part.page_stale &&
    !part.page_fallback &&
    (part.lag_commits === undefined || part.lag_commits === 0) &&
    (part.failing_tiers === undefined || (Array.isArray(part.failing_tiers) && !part.failing_tiers.length))
  );
}

// The published head covers the walk. Each file can have an older
// revision, but all its definitions must come from that same revision.
function definitionLocations(lookup, response, repo, token) {
  const flow = response?.flow;
  const state = response?.as_of;
  const status = repo?.status;
  const prefixes = repo?.prefixes ?? [];
  if (
    typeof flow?.head !== "string" ||
    !FLOW_REVISION.test(flow.head) ||
    flow.head !== repo?.asOf ||
    !currentFlowEvidence(status, repo) ||
    status.fetch_overdue ||
    status.git_head !== flow.head ||
    !Array.isArray(prefixes) ||
    !currentFlowEvidence(response, repo) ||
    !currentFlowEvidence(flow, repo) ||
    (state != null &&
      (!currentFlowEvidence(state, repo) ||
        (state.status !== undefined && state.status !== "fresh") ||
        (state.commit !== undefined && state.commit !== flow.head))) ||
    response.at_commit ||
    response.ignored_args?.length ||
    response.coverage?.complete === false ||
    response.set_changed ||
    response.next_cursor ||
    response.cut != null ||
    flow.status !== "found" ||
    flow.epistemic !== "lower_bound" ||
    (flow.shortest !== undefined && flow.shortest !== true) ||
    flow.stop
  )
    return null;
  const { symbols, hops } = flow;
  if (
    !Array.isArray(symbols) ||
    !Array.isArray(hops) ||
    !hops.length ||
    symbols.length !== hops.length + 1 ||
    symbols.length > 32
  )
    return null;
  const locations = [];
  const ids = new Set();
  const revisions = new Map();
  for (const [i, s] of symbols.entries()) {
    if (
      !currentFlowEvidence(s, repo) ||
      typeof s.id !== "string" ||
      !s.id ||
      ids.has(s.id) ||
      typeof s.path !== "string" ||
      s.path.length > 480 ||
      (prefixes.length && !prefixes.some((p) => typeof p === "string" && s.path.startsWith(p))) ||
      !Number.isSafeInteger(s.start_line) ||
      !Number.isSafeInteger(s.end_line) ||
      s.end_line < s.start_line ||
      !LOCATION.test(s.path + ":" + s.start_line) ||
      redactSecrets(s.path, token) !== s.path ||
      typeof s.indexed_commit !== "string" ||
      !FLOW_REVISION.test(s.indexed_commit) ||
      (revisions.has(s.path) && revisions.get(s.path) !== s.indexed_commit)
    )
      return null;
    ids.add(s.id);
    revisions.set(s.path, s.indexed_commit);
    const endpoint = i === 0 ? lookup.name : i === hops.length ? lookup.flowTo : "";
    const names = flowNames(s, token);
    if (
      !names.length ||
      (endpoint &&
        !names.some((name) => name === endpoint || name.endsWith("." + endpoint) || name.endsWith("::" + endpoint)))
    )
      return null;
    const label = names[0].split(/::|\./u).at(-1);
    if (i < hops.length) {
      const step = hops[i];
      if (
        !currentFlowEvidence(step, repo) ||
        !["treesitter", "scip"].includes(step.tier) ||
        !Number.isFinite(step.confidence) ||
        step.confidence > 1 ||
        step.confidence < (step.tier === "scip" ? 1 : 0.8) ||
        step.caller !== s.id ||
        step.callee !== symbols[i + 1]?.id ||
        step.path !== s.path ||
        !Number.isSafeInteger(step.line) ||
        step.line < s.start_line ||
        step.line > s.end_line
      )
        return null;
    }
    const location = { name: label, path: s.path, line: s.start_line };
    if (i < hops.length) location.calls_at = hops[i].line;
    locations.push(location);
  }
  return locations;
}

export function definitionPathPointer(lookup, response, repo, token) {
  const locations = definitionLocations(lookup, response, repo, token);
  if (!locations) return "";
  // Keep definition lines distinct from call sites. One path never
  // proves that the index found every route between the endpoints.
  const detail = JSON.stringify({ static_call_path: locations, epistemic: "lower_bound" });
  const summary = "Loom indexed definitions in call order. Static evidence only.\n" + detail;
  if (Buffer.byteLength(summary) <= 480) return summary;
  const steps = locations.map(
    ({ name, path, line, calls_at }) =>
      name + " " + path + ":" + line + (calls_at ? " (calls at " + calls_at + ")" : ""),
  );
  return "Loom static call path in order. Each location is a candidate definition.\n- " + steps.join(" -> ");
}

function dispatchSymbol(name, path, token, requested) {
  const forms = flowNames({ name, path }, token);
  const [module, ...parts] = forms[0]?.split("::") ?? [];
  if (module !== path.slice(0, -3).replaceAll("/", ".") || !parts.every((s) => /^[A-Za-z_]\w*$/.test(s))) return "";
  const label = parts.at(-1);
  if (requested && requested !== label && !forms.includes(requested)) return "";
  return label;
}

// A parser-only index can show a specific call without establishing a
// complete caller count. A cut walk or another cause cannot support the list.
function singleDispatch(reply) {
  const { causes, epistemic, by_hop_counts: counts } = reply;
  if (!Array.isArray(causes)) return false;
  if (epistemic === "lower_bound") {
    if (reply.counts_floor !== true || causes.length !== 1 || causes[0] !== "treesitter_only_files") return false;
  } else if (epistemic !== "exact" || causes.length) return false;
  return (
    reply.ambiguous === false &&
    reply.truncated === false &&
    reply.unresolved_calls === 0 &&
    reply.ambiguous_calls === 0 &&
    counts?.[1] === 1 &&
    Object.keys(counts).length === 1 &&
    [reply.seed_symbols, reply.edges, reply.boundaries].every((list) => Array.isArray(list) && list.length === 1) &&
    !reply.boundaries_more &&
    [reply.candidates, reply.dispatch_seeds].every((list) => Array.isArray(list) && !list.length) &&
    !reply.candidate_sites &&
    !reply.cross_repo &&
    !reply.note &&
    !reply.registrations?.length &&
    !reply.registrations_more &&
    (!reply.resolved_by || reply.resolved_by === "python_module")
  );
}

// Never infer a handler path from a selected name or copy a source snippet.
// Only the server can join the dispatch key to its imported definition.
function dispatchLocations(lookup, reply, repo, token) {
  if (
    !reply ||
    !singleDispatch(reply) ||
    reply.abstain ||
    reply.partial ||
    reply.degraded ||
    reply.overlay ||
    reply.cut ||
    reply.ignored_args?.length ||
    reply.coverage?.complete === false ||
    (reply.applied &&
      (!Array.isArray(reply.applied) || reply.applied.some((a) => a?.field !== "include_per_item" || a.left_out))) ||
    reply.as_of?.stale ||
    (reply.as_of?.status && reply.as_of.status !== "fresh") ||
    (reply.as_of?.commit && reply.as_of.commit !== repo.asOf) ||
    repo.status?.fetch_overdue ||
    (repo.status?.git_head && repo.status.git_head !== repo.asOf)
  )
    return null;
  const [edge] = reply.edges;
  const [site] = reply.boundaries;
  const selection = site?.selection;
  const target = selection?.candidate;
  const line = (n) => Number.isSafeInteger(n) && n > 0 && n < 1e9;
  if (
    edge?.edge_kind !== "calls" ||
    edge.via ||
    edge.via_override ||
    (edge.resolved !== undefined && edge.resolved !== true) ||
    !["treesitter", "scip"].includes(edge.tier) ||
    edge.confidence !== 1 ||
    edge.to_symbol !== reply.seed_symbols[0] ||
    edge.from_symbol_id === edge.to_symbol_id ||
    ![edge.from_symbol_id, edge.to_symbol_id].every((id) => typeof id === "string" && /^[a-f0-9]{32}$/.test(id)) ||
    site?.form !== "keyed_dispatch" ||
    site.owner !== edge.to_symbol_id ||
    typeof site.key !== "string" ||
    !/^[A-Za-z0-9_][\w-]{0,63}$/.test(site.key) ||
    redactSecrets(site.key, token) !== site.key ||
    !target ||
    typeof target.head !== "string" ||
    !/^[a-f0-9]{40}$/.test(target.head) ||
    target.head !== repo.asOf ||
    !line(target.import_line) ||
    !line(selection.line) ||
    !validName(selection.name, token) ||
    !/^[A-Za-z_]\w{0,127}$/.test(selection.name)
  )
    return null;
  const sites = [edge, site, target];
  for (const point of sites) {
    const path = point.path;
    if (
      typeof path !== "string" ||
      path.length > 256 ||
      !path.endsWith(".py") ||
      !line(point.line) ||
      !LOCATION.test(path + ":" + point.line) ||
      redactSecrets(path, token) !== path
    )
      return null;
  }
  if (new Set(sites.map((s) => s.path)).size !== 3) return null;
  const caller = dispatchSymbol(edge.from_symbol, edge.path, token);
  const dispatcher = dispatchSymbol(edge.to_symbol, site.path, token, lookup.name);
  if (!caller || !dispatcher) return null;
  const files = {
    immediate_caller: { name: caller, path: edge.path, call_line: edge.line },
    dispatcher: {
      name: dispatcher,
      path: site.path,
      key: site.key,
      dispatch_line: site.line,
      selection_line: selection.line,
      import_line: target.import_line,
    },
    selected_handler: { name: selection.name, path: target.path, definition_line: target.line },
  };
  return files;
}

export function dispatchPointer(lookup, reply, repo, token) {
  const files = dispatchLocations(lookup, reply, repo, token);
  if (!files) return "";
  const floor = reply.epistemic === "lower_bound" ? " Other callers may exist." : "";
  return "Loom indexed files in call order. Static candidates only." + floor + "\n" + JSON.stringify(files);
}

// An explicit location request can use the same evidence as a pointer
// without asking another reader to parse the displayed text.
export function codeLocations(lookup, response, repo, token) {
  if (
    !response ||
    response.abstain ||
    response.ambiguous ||
    response.partial ||
    response.epistemic === "partial" ||
    response.degraded ||
    response.overlay ||
    response.stale ||
    response.ignored_args?.length ||
    response.set_changed ||
    response.coverage?.complete === false ||
    response.next_cursor ||
    response.truncated ||
    response.cut != null ||
    !repo ||
    typeof repo.asOf !== "string" ||
    !FLOW_REVISION.test(repo.asOf) ||
    repo.status?.git_head !== repo.asOf ||
    repo.status.fetch_overdue ||
    !currentFlowEvidence(repo.status, repo) ||
    (response.org != null && response.org !== repo.org) ||
    (response.namespace != null && response.namespace !== repo.namespace)
  )
    return null;
  const state = response.as_of;
  if (
    state != null &&
    (!currentFlowEvidence(state, repo) ||
      (state.status !== undefined && state.status !== "fresh") ||
      (state.commit !== undefined && state.commit !== repo.asOf))
  )
    return null;
  let kind, locations;
  if (lookup.definitions) {
    const chain = definitionLocations(lookup, response, repo, token);
    if (!chain) return null;
    kind = "static_call_path";
    locations = chain.map((step) => ({ role: "definition", ...step }));
  } else if (lookup.dispatch) {
    const chosen = dispatchLocations(lookup, response, repo, token);
    if (!chosen) return null;
    kind = "keyed_dispatch";
    const { name, path, dispatch_line, selection_line, import_line } = chosen.dispatcher;
    locations = [
      { role: "immediate_caller", ...chosen.immediate_caller },
      { role: "dispatcher", name, path, dispatch_line, selection_line, import_line },
      { role: "selected_handler", ...chosen.selected_handler },
    ];
  } else if (lookup.traceback) {
    const hit = tracebackLocation(lookup, response, repo, token);
    if (!hit) return null;
    kind = "traceback";
    locations = [{ role: "exception", ...hit }];
  } else return null;
  const prefixes = repo.prefixes ?? [];
  const evidence = lookup.traceback ? response.definitions : locations;
  if (
    !Array.isArray(prefixes) ||
    (prefixes.length && evidence.some(({ path }) => !prefixes.some((p) => typeof p === "string" && path.startsWith(p))))
  )
    return null;
  return {
    status: "found",
    kind,
    commit: repo.asOf,
    epistemic: lookup.traceback ? "numbered_source" : "lower_bound",
    locations,
  };
}

// Only a local-read card can supply a range. An older server might
// ignore source_mode and send a body. Never forward that response.
export function editPointer(name, response, token) {
  const [file, number] = name.split(":");
  const line = Number(number);
  const unit = response.definitions?.[0];
  const plan = response.edit_budget;
  const span = plan?.read_lines;
  if (
    response.definitions?.length !== 1 ||
    response.ambiguous ||
    response.partial ||
    response.abstain ||
    response.epistemic === "partial" ||
    response.as_of?.stale ||
    unit?.path !== file ||
    unit?.granularity !== "card" ||
    !unit.elided ||
    unit.body ||
    plan?.source_mode !== "local_read" ||
    plan.source_unverified ||
    !/^[a-f0-9]{40}$/.test(plan.indexed_commit) ||
    !Array.isArray(span) ||
    span.length !== 2 ||
    !span.every(Number.isSafeInteger) ||
    !Number.isSafeInteger(unit.start_line) ||
    !Number.isSafeInteger(unit.end_line) ||
    unit.start_line < 1 ||
    span[0] < unit.start_line ||
    span[1] > unit.end_line ||
    span[0] > line ||
    span[1] < line ||
    span[1] - span[0] >= 7
  )
    return "";
  const lead =
    "Loom index pointers for this prompt, candidates: read locally and check against " +
    plan.indexed_commit.slice(0, 12) +
    ":\n- " +
    file +
    ":" +
    span.join("-");
  const test = unit.examples?.[0];
  if (
    typeof test?.path !== "string" ||
    !Number.isSafeInteger(test.line) ||
    test.line < 1 ||
    !LOCATION.test(test.path + ":" + test.line) ||
    redactSecrets(test.path, token) !== test.path
  )
    return lead + " (no test location returned)";
  const withTest = lead + " (test candidate " + test.path + ":" + test.line + ")";
  return Buffer.byteLength(withTest) <= 480 ? withTest : lead + " (test location omitted)";
}

export function packPayload(text) {
  return {
    hookSpecificOutput: {
      hookEventName: "UserPromptSubmit",
      additionalContext: String(text || ""),
    },
  };
}
