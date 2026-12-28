// Team vocabulary in a coding session: the terms a namespace's admins defined, each told
// to the agent once per agent context when a prompt names it or the agent opens a file
// one of its code refs points at.
//
// The session start asks its pack for a manifest of the namespace's terms (the server's
// first-token index of every name and alias, each term's line and file line, and the
// files its refs point at) and splits it into two session files, so a hook parses only
// its own: `vocabulary-match` for the prompt hooks and `vocabulary-paths` for the file
// hook. A prompt is then matched here, with no request: the words of the text the server
// would receive (`sentQuery`) are folded as names are (lib/vocabulary-fold.mjs) and looked
// up in the shipped index, the rules of server/identity/domain/vocabulary_match.py, held to
// tests/fixtures/vocabulary-match.json. Where the prompt's recall runs, the server's own
// decision wins, since only it knows the governed definitions it printed (a term whose
// line shows no code ref gives way to one, `shadowed`); a shadowed line comes back when
// this agent context was not given the whole definition that won. `namespace.try_ontology`
// answers a prompt the manifest cannot: one cut at its byte bounds, or a start that
// could not read the vocabulary at all (a stub match file).

import fs from "node:fs";
import path from "node:path";

import { okBody, postBoundedResult, refusedToken, resolveServerUrl } from "./loom-client.mjs";
import { recalledDataBlock } from "./prompt-recall.mjs";
import {
  readJsonFile,
  readSessionState,
  removeFile,
  sessionStatePath,
  touchPrivateFile,
  writeJsonFile,
  writeSessionState,
} from "./tmp-state.mjs";
import { isLetter, isUpper, singular, subtokens } from "./vocabulary-fold.mjs";

// The block's first two lines, as the server writes them (vocabulary_render.LABEL, LEAD).
export const LABEL = "Team vocabulary";
export const LEAD = "Terms defined by this namespace's admins. Where the code disagrees, the code wins.";
// The terms one prompt and one file deliver, and the tokens of a file's line
// (vocabulary_render.PROMPT_ENTRIES, FILE_ENTRIES, LINE_TOKENS_MAX).
export const PROMPT_ENTRIES = 5;
export const FILE_ENTRIES = 3;
export const LINE_TOKENS_MAX = 200;
// The entries each per-agent-context file keeps: the terms told (what a request's
// `vocabulary_seen` takes) and the records given whole.
export const SEEN_MAX = 200;

const MATCH_FILE = "vocabulary-match";
const PATHS_FILE = "vocabulary-paths";
const SEEN_FILE = "vocabulary-seen";
const HELD_FILE = "vocabulary-held";

// --- matching ------------------------------------------------------------------

const IN_WORD = /^[\p{L}\p{N}_\-.]$/u;
const DIGIT = /^\p{Nd}$/u;
// Python's str.isspace.
const SPACE = /^[\t-\r\x1c-\x20\x85\xa0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000]$/u;
// What a word written as code follows or is followed by.
const CODE_BEFORE = [".", "#", "/", "@", "::"];
const CODE_AFTER = ["(", "[", "::"];
// What ends a sentence, and the openers a sentence's first word may follow.
const SENTENCE_ENDS = new Set([".", "!", "?", "\n"]);
const OPENERS = new Set(Array.from("\"'“‘«([{*>#-"));

/** The spans between a run of backticks and the next run of as many. */
function codeSpans(chars) {
  const spans = [];
  let open = null;
  for (let i = 0; i < chars.length; ) {
    if (chars[i] !== "`") {
      i += 1;
      continue;
    }
    let end = i;
    while (chars[end] === "`") end += 1;
    if (!open) open = [i, end];
    else if (end - i === open[1] - open[0]) {
      spans.push([open[1], i]);
      open = null;
    }
    i = end;
  }
  return spans;
}

const textAt = (chars, start, end) => chars.slice(Math.max(0, start), end).join("");

function sentenceStart(chars, at) {
  let i = at - 1;
  while (i >= 0 && chars[i] !== "\n" && (SPACE.test(chars[i]) || OPENERS.has(chars[i]))) i -= 1;
  return i < 0 || SENTENCE_ENDS.has(chars[i]);
}

/** The run `chars[start:end]` cut at each `.` with a letter on both sides. */
function splitAtDots(chars, start, end) {
  const parts = [];
  for (let dot = start + 1; dot < end - 1; dot += 1) {
    if (chars[dot] === "." && isLetter(chars[dot - 1]) && isLetter(chars[dot + 1])) {
      parts.push([start, dot]);
      start = dot + 1;
    }
  }
  parts.push([start, end]);
  return parts;
}

/** The written words of `text`, NFKC-normalised, each with its folded tokens and
 *  whether it is written as code (in backticks, with `_`, a digit or a capital past its
 *  first letter, next to code punctuation, or cut from another word by a `.`) or is a
 *  capital away from a sentence's start. Offsets count code points. */
export function words(text) {
  const chars = Array.from(String(text).normalize("NFKC"));
  const spans = codeSpans(chars);
  const out = [];
  for (let i = 0; i < chars.length; ) {
    if (!IN_WORD.test(chars[i])) {
      i += 1;
      continue;
    }
    let start = i;
    let end = i;
    while (end < chars.length && IN_WORD.test(chars[end])) end += 1;
    i = end;
    while (start < end && ".-".includes(chars[start])) start += 1;
    while (end > start && ".-".includes(chars[end - 1])) end -= 1;
    const parts = splitAtDots(chars, start, end);
    for (const [s, e] of parts) {
      const written = chars.slice(s, e);
      const tokens = subtokens(written.join("")).map(singular);
      if (!tokens.length) continue;
      const code =
        parts.length > 1 ||
        spans.some(([open, close]) => open <= s && s < close) ||
        written.slice(1).some(isUpper) ||
        written.includes("_") ||
        written.some((c) => DIGIT.test(c)) ||
        CODE_BEFORE.some((mark) => textAt(chars, s - mark.length, s) === mark) ||
        CODE_AFTER.some((mark) => textAt(chars, e, e + mark.length) === mark);
      const capital = isUpper(written[0]) && !sentenceStart(chars, s);
      out.push({ tokens, start: s, end: e, code, capital });
    }
  }
  return out;
}

/** The first `limit` terms of `match` (a match file: the manifest's `first` index and
 *  its entries) that `text` names and `seen` (a Set of ids) does not hold, in text
 *  order: [{entry, id, alias}]. Only a word's first token probes the index; the longest
 *  key that fits a span wins it whatever then happens to it (a term matched before, or
 *  a common word not written as code), and a span ends at a word's end. */
export function matchPrompt(match, text, { seen = new Set(), limit = PROMPT_ENTRIES } = {}) {
  const first = match?.first;
  const entries = Array.isArray(match?.entries) ? match.entries : [];
  if (!first || typeof first !== "object") return [];
  const ws = words(text);
  const tokens = [];
  const wordOf = [];
  const last = [];
  const firsts = ws.map((w, i) => {
    const at = tokens.length;
    for (const token of w.tokens) {
      tokens.push(token);
      wordOf.push(i);
      last.push(false);
    }
    last[tokens.length - 1] = true;
    return at;
  });
  const matched = new Set();
  const found = [];
  for (let i = 0; i < ws.length; ) {
    const at = firsts[i];
    const keys = Object.hasOwn(first, tokens[at]) && Array.isArray(first[tokens[at]]) ? first[tokens[at]] : [];
    let spanEnd = -1;
    for (const key of keys) {
      const rest = Array.isArray(key?.rest) ? key.rest : [];
      const end = at + rest.length;
      if (end >= tokens.length || !last[end] || rest.some((t, k) => tokens[at + 1 + k] !== t)) continue;
      if (spanEnd < 0) spanEnd = end;
      else if (end < spanEnd) break; // only keys as long as the one that won the span
      if (matched.has(key.entry)) continue;
      if (key.code_only && !(ws[i].code || ws[i].capital)) continue;
      matched.add(key.entry);
      const id = entries[key.entry]?.id;
      if (typeof id !== "string" || seen.has(id)) continue;
      found.push({ entry: key.entry, id, alias: String(key.alias || "") });
      if (found.length >= limit) return found;
    }
    i = spanEnd >= 0 ? wordOf[spanEnd] + 1 : i + 1;
  }
  return found;
}

/** The entry indexes whose refs point at `relPath` (repository-relative) in any of the
 *  repositories `repoIds` names, in the manifest's order. */
export function entriesForFile(paths, repoIds, relPath) {
  const out = new Set();
  for (const id of repoIds) {
    const key = `${id}:${relPath}`;
    if (Object.hasOwn(paths, key) && Array.isArray(paths[key])) for (const i of paths[key]) out.add(i);
  }
  return [...out].sort((a, b) => a - b);
}

// --- text ------------------------------------------------------------------------

/** The length of `text` in code points once `<` and `>` are escaped, as the server
 *  counts every budget (vocabulary_render.shown_chars). */
export function shownChars(text) {
  let n = 0;
  for (const c of String(text)) n += c === "<" || c === ">" ? 4 : 1;
  return n;
}

export const tokensOf = (chars) => (chars ? Math.max(1, Math.floor(chars / 4)) : 0);

/** The block of `entries[i][field]` for each of `indexes`, in order, within `maxTokens`
 *  with its label and lead: a line that does not fit is left out, and a later one may
 *  still fit (vocabulary_render.prompt_block). {text, served, tokens}; "" for no line. */
export function renderBlock(
  entries,
  indexes,
  { field = "line", maxTokens = Infinity, label = LABEL, lead = LEAD } = {},
) {
  const head = `${label}\n${lead}`;
  let room = maxTokens * 4 - shownChars(head);
  const lines = [];
  const served = [];
  for (const i of indexes) {
    const line = entries[i]?.[field];
    const cost = shownChars(`\n- ${line}`);
    if (typeof line !== "string" || !line || cost > room) continue;
    lines.push(`- ${line}`);
    served.push(entries[i].id);
    room -= cost;
  }
  if (!lines.length) return { text: "", served, tokens: 0 };
  const text = [head, ...lines].join("\n");
  return { text, served, tokens: tokensOf(shownChars(text)) };
}

/** Vocabulary text as the agent reads it: `<` and `>` escaped, as the pack escapes the
 *  section, inside a recalled-data block whose note names shared namespaces. */
export function vocabularyContext(text) {
  return recalledDataBlock(String(text).replaceAll("<", "&lt;").replaceAll(">", "&gt;"), { shared: true });
}

// --- session files -----------------------------------------------------------------

/** The key a hook payload's agent context is held under: a subagent's id, or the main thread's. */
export const agentKeyOf = (payload) => (typeof payload?.agent_id === "string" && payload.agent_id.trim()) || "main";

/** Keep both of the session's files from the sweep of state untouched for a day
 *  (sweepStaleStateFiles) while a hook reads either: a start writes them once, and a
 *  session can stay open longer than that. */
function keepVocabulary(sessionId) {
  touchPrivateFile(sessionStatePath(MATCH_FILE, sessionId));
  touchPrivateFile(sessionStatePath(PATHS_FILE, sessionId));
}

/** The session's match file, or null when it has none. */
export function readVocabularyMatch(sessionId) {
  const m = readJsonFile(sessionStatePath(MATCH_FILE, sessionId), null);
  if (!m || typeof m.first !== "object" || !m.first || !Array.isArray(m.entries)) return null;
  keepVocabulary(sessionId);
  return m;
}

/** Whether the session holds a match file, a manifest's or a stub, read without parsing it. */
export function hasVocabularyMatch(sessionId) {
  return fs.existsSync(sessionStatePath(MATCH_FILE, sessionId));
}

/** The session's paths file, or null when it has none. */
export function readVocabularyPaths(sessionId) {
  const p = readJsonFile(sessionStatePath(PATHS_FILE, sessionId), null);
  if (!p || typeof p.paths !== "object" || !p.paths || typeof p.entries !== "object" || !p.entries) return null;
  keepVocabulary(sessionId);
  return p;
}

/** Split a version-1 manifest into the session's two files (0600, writeJsonFile): the
 *  match file holds the index and each entry's line, the paths file the paths and the
 *  file lines of the entries a path names, by their manifest index. A manifest with no
 *  path writes no paths file. */
export function writeVocabulary(sessionId, manifest) {
  const { label, lead, first, entries, paths = {} } = manifest;
  writeJsonFile(sessionStatePath(MATCH_FILE, sessionId), {
    label,
    lead,
    first,
    entries: entries.map((e) => ({ id: e.id, line: e.line || "" })),
    complete: manifest.complete !== false,
    lines_complete: manifest.lines_complete !== false,
    prompt_tokens: Number(manifest.prompt_tokens) || 0,
  });
  const named = Object.fromEntries(
    [...new Set(Object.values(paths).flat())].map((i) => [i, { id: entries[i]?.id, file_line: entries[i]?.file_line }]),
  );
  if (!Object.keys(named).length) removeFile(sessionStatePath(PATHS_FILE, sessionId));
  else writeJsonFile(sessionStatePath(PATHS_FILE, sessionId), { label, lead, paths, entries: named });
}

/** A match file with no term that says it is not complete, and no paths file: a start
 *  that could not tell whether the namespace delivers terms leaves each prompt to the
 *  server. */
export function writeVocabularyStub(sessionId) {
  writeJsonFile(sessionStatePath(MATCH_FILE, sessionId), { stub: true, first: {}, entries: [], complete: false });
  removeFile(sessionStatePath(PATHS_FILE, sessionId));
}

/** Remove both files: the namespace delivers no term to this session. */
export function forgetVocabulary(sessionId) {
  removeFile(sessionStatePath(MATCH_FILE, sessionId));
  removeFile(sessionStatePath(PATHS_FILE, sessionId));
}

/** The strings `agentKey` holds in `all`, the object of a file kept per agent context. */
function idsOf(all, agentKey) {
  const ids = Object.hasOwn(all, agentKey) ? all[agentKey] : [];
  return Array.isArray(ids) ? ids.filter((id) => typeof id === "string") : [];
}

/** Add `ids` to what `agentKey` holds in the session's `file`, the last SEEN_MAX kept. */
function addIds(file, sessionId, agentKey, ids) {
  if (!ids.length) return;
  const all = readSessionState(file, sessionId);
  const kept = [...new Set([...idsOf(all, agentKey), ...ids])];
  writeSessionState(file, sessionId, { ...all, [agentKey]: kept.slice(-SEEN_MAX) });
}

/** The ids of the terms the agent context `agentKey` was told in this session. */
export function readSeen(sessionId, agentKey) {
  return idsOf(readSessionState(SEEN_FILE, sessionId), agentKey);
}

/** Add `ids` to the terms `agentKey` was told. */
export function addSeen(sessionId, agentKey, ids) {
  addIds(SEEN_FILE, sessionId, agentKey, ids);
}

/** The citations of the records the prompt recall gave the agent context `agentKey`
 *  whole (renderRecall's `whole`). Only such a definition stands in for the term it
 *  shadows: the recall's own list of shown records (lib/shown-records.mjs) also holds
 *  the ones it cut or left to the file hook. */
export function readHeld(sessionId, agentKey) {
  return idsOf(readSessionState(HELD_FILE, sessionId), agentKey);
}

/** Add `citations` to the records `agentKey` was given whole. */
export function addHeld(sessionId, agentKey, citations) {
  addIds(HELD_FILE, sessionId, agentKey, citations);
}

/** Forget what every agent context was told and given whole: a compaction drops it
 *  from the context. */
export function forgetSeen(sessionId) {
  removeFile(sessionStatePath(SEEN_FILE, sessionId));
  removeFile(sessionStatePath(HELD_FILE, sessionId));
}

/** What a session start leaves for the session's hooks from its pack's answer `res`
 *  (null: no answer). A version-1 manifest is split into the two files. Where the start
 *  could not decide (no answer, a manifest this plugin cannot read, or a vocabulary the
 *  server could not read: `dropped`) a stub stands in. Otherwise the namespace delivers
 *  no term here, or the server does not know the field (an older one names it in
 *  `ignored_args`): no file. Off (`on` false: the mode is off, or the server refused
 *  the pack's token): no file either. Every start forgets what the agent contexts were
 *  told and given. */
export function startVocabulary(sessionId, res, { on = true } = {}) {
  forgetSeen(sessionId);
  const manifest = on ? res?.vocabulary_manifest : null;
  if (manifest?.version === 1 && Array.isArray(manifest.entries) && manifest.first) {
    writeVocabulary(sessionId, manifest);
  } else if (on && (!res || manifest || res.section_meta?.vocabulary?.dropped === true)) {
    writeVocabularyStub(sessionId);
  } else {
    forgetVocabulary(sessionId);
  }
}

// --- delivery ----------------------------------------------------------------------

/** A prompt's terms from the session's match file, with no request: {text, served, ask}.
 *  `ask`: the server should match instead, as the file does not hold every term (a cut
 *  manifest, a stub) or a matched term came without its line. */
export function localVocabulary(match, text, seen) {
  const found = matchPrompt(match, text, { seen: new Set(seen) });
  const block = renderBlock(
    match.entries,
    found.map((m) => m.entry),
    { maxTokens: Number(match.prompt_tokens) || 0, label: match.label || LABEL, lead: match.lead || LEAD },
  );
  const lineless = found.some((m) => !match.entries[m.entry]?.line);
  return { text: block.text, served: block.served, ask: match.complete === false || lineless };
}

/** The file block of the terms whose refs point at `relPaths` in the repositories
 *  `repoIds` names, from the paths file `index`, less `seen`: at most FILE_ENTRIES a
 *  file, each line without its Code part and within LINE_TOKENS_MAX, each term once. */
export function fileVocabularyBlock(index, repoIds, relPaths, seen) {
  const held = new Set(seen);
  const picked = [];
  for (const rel of relPaths) {
    let n = 0;
    for (const i of entriesForFile(index.paths, repoIds, rel)) {
      const e = index.entries[i];
      if (n === FILE_ENTRIES) break;
      if (!e?.file_line || held.has(e.id) || tokensOf(shownChars(e.file_line)) > LINE_TOKENS_MAX) continue;
      held.add(e.id);
      picked.push(i);
      n += 1;
    }
  }
  return renderBlock(index.entries, picked, { field: "file_line", label: index.label, lead: index.lead });
}

/** Whether a ref of the paths file `index` may point at the file `abs`: one of its paths
 *  ends it. Asked before any git call, so a read of a file no term names costs none. */
export function mayName(index, abs) {
  const file = String(abs).split(path.sep).join("/");
  return Object.keys(index.paths).some((key) => file.endsWith(`/${key.slice(key.indexOf(":") + 1)}`));
}

/** `namespace.try_ontology` for `text` (sentQuery's, at most 2,000 characters) less the
 *  terms `seen` holds, within `boundMs`: {text, served, entries}; {gone: true} for a 404
 *  (a replica without the op); {refused: true} for a token the server refused for good
 *  (refusedToken); null when no usable answer came in time. */
export async function askVocabulary(scope, text, seen, token, boundMs) {
  const res = await postBoundedResult(
    "namespace.try_ontology",
    { org: scope.org, namespace: scope.namespace, prompt: text, seen: seen.slice(-SEEN_MAX) },
    { token, serverUrl: resolveServerUrl(), timeoutMs: boundMs },
  );
  if (refusedToken(res)) return { refused: true };
  if (res.status === 404) return { gone: true };
  const body = okBody(res);
  if (!body) return null;
  const matched = Array.isArray(body.matched) ? body.matched : [];
  return {
    text: typeof body.text === "string" ? body.text : "",
    served: matched.map((m) => m?.id).filter((id) => typeof id === "string"),
    entries: Number(body.entries) || 0,
  };
}

/** The server's vocabulary decision in a pack answered with `include_vocabulary`, or
 *  null where it made none: no answer, or no vocabulary meta (an older server, which
 *  names the field in `ignored_args`), or `dropped`. {text, served, shadowed, none}:
 *  the block as the pack printed it, the ids it served, and each term a governed
 *  definition replaced ({id, by: the definition's citation, line}). `none`: the namespace
 *  delivers no term here. */
export function serverVocabulary(res) {
  const meta = res?.section_meta?.vocabulary;
  if (!meta || typeof meta !== "object" || meta.dropped) return null;
  if (meta.none) return { text: "", served: [], shadowed: [], none: true };
  const block = Array.isArray(res.blocks) ? res.blocks.find((b) => b?.section === "vocabulary") : null;
  const text = typeof block?.rendered === "string" ? block.rendered : "";
  const ids = text && Array.isArray(meta.served_ids) ? meta.served_ids : [];
  const shadowed = Array.isArray(meta.shadowed) ? meta.shadowed : [];
  return {
    text,
    served: ids.filter((id) => typeof id === "string"),
    shadowed: shadowed.filter((s) => ["id", "by", "line"].every((k) => typeof s?.[k] === "string")),
    none: false,
  };
}

/** The server's decision against `held`, a Set: the citations of the records this agent
 *  context was given whole since its last start or compaction. A shadowed term stays out
 *  when `held` has its `by`; any other one's line comes back after the server's lines,
 *  since the recall left that definition out or gave only its key (memory abstained, a
 *  confidence under the bar, a cut, a record left to the file hook). {text, served,
 *  withheld}. */
export function reconcileShadowed(decided, held) {
  const back = decided.shadowed.filter((s) => !held.has(s.by));
  const lines = back.map((s) => `- ${s.line}`);
  const head = decided.text || (lines.length ? `${LABEL}\n${LEAD}` : "");
  return {
    text: [head, ...lines].filter(Boolean).join("\n"),
    served: [...decided.served, ...back.map((s) => s.id)],
    withheld: decided.shadowed.filter((s) => held.has(s.by)).map((s) => s.id),
  };
}

/** The vocabulary of one prompt or one subagent's task. `res`: the pack the recall got
 *  (undefined when it did not run), `refused`: the server refused that pack's token for
 *  good (refusedToken), `held`: the citations of the records the agent context was given
 *  whole, `local`: localVocabulary's answer, `ask`: the try request, for a caller that
 *  may make one, `isStub()`: whether the session's match file is a stub, asked on a
 *  `gone` answer alone. The server's decision first; else, where `local` says so (or
 *  there is no `local`), `ask()`; else the local block. {block: {text, served} | null,
 *  seenIds, asked, forget}: `seenIds` are the terms the agent context now holds (the
 *  served ones and the shadowed ones it holds the definition of), `forget`: the namespace
 *  delivers nothing here (`none`, `entries: 0`, `gone` to a stub) or the token was
 *  refused (`refused`, the pack's or the try's). `gone` beside a manifest is no answer:
 *  a 404 came from an older replica, and a newer one answered the start. */
export async function promptVocabulary({
  local = null,
  res,
  refused = false,
  held = new Set(),
  ask = null,
  isStub = () => false,
} = {}) {
  const decided = serverVocabulary(res);
  // A refused pack ends delivery as a refused try does: the start's terms on this
  // machine are not told past a refusal the hook holds.
  if (refused || decided?.none) return { block: null, seenIds: [], asked: false, forget: true };
  if (decided) {
    const { text, served, withheld } = reconcileShadowed(decided, held);
    return { block: text ? { text, served } : null, seenIds: [...served, ...withheld], asked: false, forget: false };
  }
  const asked = Boolean(ask && (!local || local.ask));
  const answer = asked ? await ask() : null;
  if (answer?.entries === 0 || answer?.refused || (answer?.gone && isStub())) {
    return { block: null, seenIds: [], asked, forget: true };
  }
  const block = answer && !answer.gone ? answer : local;
  return {
    block: block?.text ? { text: block.text, served: block.served } : null,
    seenIds: block?.text ? block.served : [],
    asked,
    forget: false,
  };
}
