// Pure helpers for the loom-prompt-pack UserPromptSubmit hook (unit-tested).
//
// One bounded lookup per qualifying prompt: typed names use the corresponding
// code operation; concepts use search. Render pointers, respect abstention and
// confidence, and deduplicate only within this response so later edits stay visible.

import { redactHead, redactSecrets } from "./loom-client.mjs";

export const MIN_PROMPT_CHARS = 12;

/** Skip short prompts ("yes", "continue", "/compact") and slash commands. */
export function shouldAsk(prompt, minChars = MIN_PROMPT_CHARS) {
  const p = String(prompt || "").trim();
  if (p.length < minChars) return false;
  if (p.startsWith("/")) return false;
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

/** A local code task can still need saved context; supplied-only tasks cannot. */
export function shouldRecall(prompt, asksMemory) {
  if (!asksMemory) return shouldAsk(prompt);
  const p = String(prompt || "").trim();
  const query = searchQuery(p);
  return p.length >= MIN_PROMPT_CHARS && !p.startsWith("/") && !SELF_CONTAINED_RE.test(query) && !CHAT_RE.test(query);
}

const MEMORY_QUERY_RES = [
  /\b(?:did|have) (?:we|i) (?:decide|choose|say|save)\b|\bcite (?:the )?saved (?:decision|memory|preference)\b|^(?:remember|recall (?:our|my)|save (?:this|that) (?:fact|decision))\b/i,
  /^(?:recall|retrieve|find|show(?: me)?) (?:(?:the|my|our) )?(?:saved|recorded) (?:decisions?|memor(?:y|ies)|preferences?|conventions?|lessons?)\b/i,
  /^what (?:is|are) (?:my|our) (?:(?:saved|recorded) )?(?:decisions?|memor(?:y|ies)|preferences?|conventions?|lessons?)\b/i,
];

export function memoryRequested(prompt) {
  const query = searchQuery(prompt);
  return MEMORY_QUERY_RES.some((pattern) => pattern.test(query));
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

/** Select only explicit named lookups; unclear code questions retain semantic search. */
export function codeLookup(prompt, token) {
  if (!shouldAsk(prompt)) return null;
  const query = searchQuery(prompt).slice(0, 2000);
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
      if (/^(?:a|an|the|this|that|these|those|it|my|our|your)$/i.test(name)) continue;
      if (op === "code.symbol") {
        const includeBody =
          pattern === DEFINITION_RES[1] || /\b(?:what does|how does|explain)\b/i.test(query.slice(match[0].length));
        return { op, name, includeBody };
      }
      return { op, name };
    }
  }
  if (memoryRequested(query)) return null;
  return { op: "code.search", prompt };
}

/** Typed requests carry only a validated identifier, identity and fixed bounds. */
export function lookupBody(repo, lookup, { topK = 3, token } = {}) {
  if (lookup.op === "code.search") return searchBody(repo, lookup.prompt, { topK, token });
  const name = String(lookup.name || "");
  if (
    !/^[A-Za-z_]\w*(?:(?:::|\.)[A-Za-z_]\w*)*$/.test(name) ||
    name.length > 256 ||
    redactSecrets(name, token) !== name
  )
    return null;
  const body = {
    org: repo.org,
    namespace: repo.namespace,
    name,
    include_lessons: false,
    consumer: "claude-code-prompt-pack",
  };
  if (lookup.op === "code.symbol")
    return {
      ...body,
      token_budget: 600,
      include_body: lookup.includeBody === true,
      include_history: false,
      include_examples: false,
      uses: false,
      uses_brief: false,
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

/** The text to search the index with: the request inside a wrapper block when
 *  there is one, without the sentences that only instruct the agent (how to
 *  work, how to format the answer) — their words match CI scripts and tests,
 *  not the code the request is about. */
export function searchQuery(prompt) {
  const p = String(prompt || "");
  const wrapped = wrappedBlock(p);
  const body = wrapped !== null && wrapped.length >= MIN_PROMPT_CHARS ? wrapped : p;
  const kept = body.split(/(?<=[.!?])\s+|\n{2,}/).filter((sentence) => !INSTRUCTION_RE.test(sentence));
  const q = kept.join(" ").replace(/\s+/g, " ").trim();
  return q.length >= MIN_PROMPT_CHARS ? q : p.trim();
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

/** Body for the per-prompt code.search. The query is redacted: code.search
 *  keeps it in loom.code_search_trace. */
export function searchBody(repo, prompt, { topK = 3, token } = {}) {
  return {
    org: repo.org,
    namespace: repo.namespace,
    query: redactHead(searchQuery(prompt), 2000, token).slice(0, 2000),
    top_k: topK,
    token_budget: 600,
    bodies: "none",
    annotate: false,
    // the pointers are all this hook renders; the pre-edit hook serves the files' memories
    include_lessons: false,
    consumer: "claude-code-prompt-pack",
  };
}

/** Gate on the index's own verdict, not on the caller's optimism: the answer
 *  it labels low-risk (`retrieval_risk`, banded by the deployment's own
 *  settings), or `minConfidence` when the caller names one. Low risk says the
 *  index probably holds code about the prompt: a prompt about another
 *  repository usually reads medium or high, and about one in five still read
 *  low. It does not say the pointers are the right ones: a file to change was
 *  among the first three for about two prompts in three. A search with no
 *  semantic leg (no embedding model, a failed leg) reads medium. The model
 *  re-reads the pointers on every later request, so a medium or high risk
 *  sends none. */
export function accept(res, minConfidence = null) {
  if (!res || res.abstain) return false;
  if (!Array.isArray(res.results) || !res.results.length) return false;
  if (minConfidence === null) return res.retrieval_risk === "low";
  return Number(res.retrieval_confidence || 0) >= minConfidence;
}

// The chunk kinds that are a definition: a function or method, a class, and the
// named symbol an exact-name search returns. `file_header` (a file's leading
// comments and imports) and `comment_block` are never one; `other` is whatever
// is left: module-level code in a parsed language, and every chunk of a file
// the index reads without symbols (Kotlin, Ruby, PHP, C#, Swift, SQL, YAML).
const DEFINITION_KINDS = new Set(["function", "class_skeleton", "symbol"]);
const PREAMBLE_KINDS = new Set(["file_header", "comment_block"]);
// Languages whose functions and classes the index extracts, so a unit that is
// not one is module-level code. In any other file `other` is all there is.
const SYMBOL_LANGUAGE_RE = /\.(?:py|pyi|c|cc|cpp|cxx|h|hpp|hxx|ts|tsx|mts|cts|js|jsx|mjs|cjs|go|rs|java)$/i;
// The hook's own reading of a test path: a test, tests, __tests__, spec or
// specs directory, or a test-named file in any language. The index's ranking
// demotes test directories and C++ test files only, and examples, fuzzers and
// benchmarks with them.
const TEST_PATH_RE =
  /(?:^|\/)(?:tests?|__tests__|specs?)\/|(?:^|\/)(?:g?test_[^/]+|[^/]+[_-]test|[^/]+\.(?:test|spec)|[^/]*Tests?)\.\w+$/;
// Documentation and release notes, as the index's prose rule reads a path.
const PROSE_EXT_RE = /\.(?:md|mdx|markdown|rst|adoc|txt)$/i;
const PROSE_NAME_RE = /(?:^|\/)(?:CHANGELOG|CHANGES|HISTORY|NEWS|RELEASE[-_]?NOTES)(?:\.[a-z]+)?$/i;
const CODE_EXT_RE = /\.(?:py|pyi|h|hpp|c|cc|cpp|cxx|go|rs|ts|tsx|js|jsx|java|kt|sql|sh)$/;

function isProsePath(path) {
  if (/(?:^|\/)cmakelists\.txt$/i.test(path)) return false;
  return PROSE_EXT_RE.test(path) || (PROSE_NAME_RE.test(path) && !CODE_EXT_RE.test(path));
}

// The index ranks tests first for a query that holds one of TEST_WORDS and
// stops demoting prose for one that holds one of DOC_WORDS. The hook reads the
// query the same way, so it keeps what the index ranked on purpose
// (tests/fixtures/search-intent.json holds both sides to one rule).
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
// can ask for tests or documentation: the server's `code_search_query_max_tokens`
// default and its intent head.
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

/** What the index reads `query` as asking for. */
export function searchIntent(query) {
  const all = lexemes(query);
  const read = all.length > LONG_QUERY_LEXEMES ? all.slice(0, INTENT_HEAD_LEXEMES) : all;
  return { tests: read.some((word) => TEST_WORDS.has(word)), docs: read.some((word) => DOC_WORDS.has(word)) };
}

/** Whether a search answer to `query` holds a pointer worth carrying. `accept`
 *  says the index holds code about the query; the model re-reads the pointers
 *  on every later request, so an answer of only these sends none: prose the
 *  query did not ask for, tests it did not ask for, a file's leading comments
 *  and imports, and module-level code of a language the index extracts
 *  definitions from. */
export function worthSending(res, query) {
  const intent = searchIntent(query);
  return (res?.results || []).some((unit) => {
    const path = String(unit.path || "");
    if (isProsePath(path)) return intent.docs;
    if (TEST_PATH_RE.test(path)) return intent.tests;
    if (PREAMBLE_KINDS.has(unit.kind)) return false;
    return DEFINITION_KINDS.has(unit.kind) || !SYMBOL_LANGUAGE_RE.test(path);
  });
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
 */
export function renderPack(res, { cap = 3, header } = {}) {
  const seenSet = new Set();
  const lines = [];
  for (const u of res.results || []) {
    const ptr = pointerOf(u);
    if (!u.path || seenSet.has(ptr)) continue;
    seenSet.add(ptr);
    const sym = u.symbol ? ` ${u.symbol}` : "";
    const sig = u.signature ? ` — ${String(u.signature).slice(0, 80)}` : "";
    lines.push(`- ${ptr}${sym}${sig}`);
    if (lines.length >= cap) break;
  }
  if (!lines.length) return { text: "" };
  // The default lead opens with a prefix the server knows as Loom's own words. It
  // carries no confidence: that number says the index holds an answer, not that
  // these pointers are it.
  const lead =
    header || "Loom index pointers for this prompt, candidates: Read a line range to check one, search if none fits:";
  return { text: `${lead}\n${lines.join("\n")}` };
}

export function packPayload(text) {
  return {
    hookSpecificOutput: {
      hookEventName: "UserPromptSubmit",
      additionalContext: String(text || ""),
    },
  };
}
