// Replays hook events through the Claude Code plugin's own functions for
// bench/vocabulary_delivery: one JSON event a line on stdin, one result a line on stdout.
//
//   node plugin_driver.mjs <plugin directory>
//
// It opens no connection. Where a hook would post, it writes {"call": op, "body": body}
// and reads {"answer": <the server's answer, or null>} on the next line; live.py posts.
// A namespace.try_ontology call is the request askVocabulary would have sent. Session
// files go to the temporary directory, which live.py makes private to the run.
//
// Events:
//   {"op": "start", "key", "scope", "vocabulary"}  the session start's pack, kept under `key`
//   {"op": "prompt", "session", "start", "scope", "prompt", "outcome", "extra", "top_k_extra"}
//    extra: tokens added to the hook's recall budget, and four characters each to its
//    character cap; top_k_extra: records added to its top_k (both for the matched arm)
//   {"op": "file", "session", "start", "path", "repo_ids"}
//   {"op": "cost", "match_bytes", "paths_bytes", "prompt_chars", "runs"}
// A session's files are written from its `start` answer at its first event.

import fs from "node:fs";
import path from "node:path";
import readline from "node:readline";
import { pathToFileURL } from "node:url";

const pluginDir = path.resolve(process.argv[2] || "");
const lib = (name) => import(pathToFileURL(path.join(pluginDir, "lib", name)).href);
const vocab = await lib("vocabulary.mjs");
const recall = await lib("prompt-recall.mjs");
const pack = await lib("prompt-pack.mjs");
const start = await lib("session-start.mjs");
const client = await lib("loom-client.mjs");
const state = await lib("tmp-state.mjs");

// The hook's defaults: the driver's environment sets none of its LOOM_PROMPT_RECALL_* knobs.
const { minConf: MIN_CONF, topK: TOP_K, budget: BUDGET, maxChars: MAX_CHARS } = recall.recallSettings({});
const AGENT = "main";
// context.pack's top_k bound (server/memory/api/models_context.py).
const PACK_TOP_K_MAX = 20;
// What hooks/loom-prompt-recall.mjs counts as a prompt that asks memory.
const MEMORY_WORDS =
  /\b(?:remember|recall|memory|memories|decisions?|conventions?|lessons?|preferences?|constraints?)\b/i;
const VOCABULARY_FIELDS = ["include_vocabulary", "vocabulary_seen", "vocabulary_query", "vocabulary_manifest"];

const lines = readline.createInterface({ input: process.stdin })[Symbol.asyncIterator]();
const write = (obj) => process.stdout.write(`${JSON.stringify(obj)}\n`);

async function read() {
  const { value, done } = await lines.next();
  if (done) process.exit(0);
  return JSON.parse(value);
}

async function call(op, body) {
  write({ call: op, body });
  const reply = await read();
  return reply.answer ?? null;
}

const starts = new Map(); // start key -> {res, on}
const begun = new Set(); // sessions whose files were written

/** The session's files, written from its start's answer at its first event. */
function ensureSession(session, key) {
  const s = starts.get(key);
  if (!s) throw new Error(`no start ${key}`);
  if (!begun.has(session)) {
    vocab.startVocabulary(session, s.res, { on: s.on });
    begun.add(session);
  }
  return s;
}

async function onStart(ev) {
  const env = { LOOM_VOCABULARY: ev.vocabulary ? "on" : "off" };
  const body = start.startPackBody(ev.scope, { session_id: ev.key }, { env });
  starts.set(ev.key, { res: await call("context.pack", body), on: ev.vocabulary });
  return {};
}

/** The recall's answer under a forced outcome: its memory verdict trusted, abstained,
 *  or under MIN_CONF; as the server answered when `outcome` is empty. */
function forced(res, outcome) {
  const meta = res?.section_meta;
  if (!meta || !outcome) return res;
  for (const verdict of [meta.memories, meta.decisions].filter(Boolean)) {
    if (outcome === "printed") {
      verdict.abstain = false;
      verdict.retrieval_confidence = Math.max(MIN_CONF, Number(verdict.retrieval_confidence) || 0);
    } else if (outcome === "abstained") {
      verdict.abstain = true;
    } else if (outcome === "below_min_conf") {
      verdict.abstain = false;
      verdict.retrieval_confidence = MIN_CONF / 2;
    }
  }
  return res;
}

/** The first prompt's recall, as recall() in hooks/loom-prompt-recall.mjs runs it, or
 *  null where its gates keep it from running. A copy of the hook's gates (the hook
 *  exports none); the unit test checks MEMORY_WORDS against the hook's text. */
async function promptRecall(ev, match, seen) {
  const prompt = ev.prompt;
  const lookup = client.planeEnabled("code", {}) ? pack.codeLookup(prompt) : null;
  const asksMemory =
    pack.historyCue(prompt) || pack.memoryRequested(prompt) || MEMORY_WORDS.test(pack.searchQuery(prompt));
  if (!pack.shouldRecall(prompt, asksMemory) || (lookup?.name && !asksMemory)) return null;
  const cueQuery = pack.historyCue(prompt) ? pack.historyQuery(prompt) : "";
  const historyPass = cueQuery !== "";
  const query = historyPass ? cueQuery : prompt;
  const extra = ev.extra || 0;
  const body = recall.recallBody(ev.scope, { session_id: ev.session }, prompt, {
    budget: BUDGET + extra,
    topK: Math.min(PACK_TOP_K_MAX, TOP_K + (ev.top_k_extra || 0)),
    deadlineMs: recall.recallBoundMs(),
    sections: historyPass ? recall.RECALL_SECTIONS : recall.MEMORY_SECTIONS,
    historyCue: historyPass,
    query,
    includeVocabulary: Boolean(match),
    vocabularySeen: seen,
    vocabularyQuery: query !== prompt ? prompt : undefined,
  });
  const res = forced(await call("context.pack", body), ev.outcome);
  const fields = VOCABULARY_FIELDS.filter((f) => f in body);
  const accepted = recall.acceptedSections(res, MIN_CONF);
  if (!accepted.size) return { res, held: new Set(), text: "", fields };
  const { text, whole } = recall.renderRecall(res, [], { maxChars: MAX_CHARS + 4 * extra, accepted });
  return { res, held: new Set(whole), text, fields };
}

async function onPrompt(ev) {
  const s = ensureSession(ev.session, ev.start);
  const match = s.on ? vocab.readVocabularyMatch(ev.session) : null;
  const seen = match ? vocab.readSeen(ev.session, AGENT) : [];
  const ran = await promptRecall(ev, match, seen);
  let requests = 0;
  let block = null;
  if (match) {
    const text = recall.sentQuery(ev.prompt);
    // A copy of askVocabulary's request and its reading of the answer, through live.py,
    // without its 404 branch: a run's namespaces keep their terms until it ends.
    const ask = async () => {
      requests += 1;
      const body = { org: ev.scope.org, namespace: ev.scope.namespace, prompt: text, seen: seen.slice(-vocab.SEEN_MAX) };
      const res = await call("namespace.try_ontology", body);
      if (!res || typeof res !== "object") return null;
      const matched = Array.isArray(res.matched) ? res.matched : [];
      return {
        text: typeof res.text === "string" ? res.text : "",
        served: matched.map((m) => m?.id).filter((id) => typeof id === "string"),
        entries: Number(res.entries) || 0,
      };
    };
    const decided = await vocab.promptVocabulary({
      local: vocab.localVocabulary(match, text, seen),
      res: ran?.res,
      held: ran?.held,
      isStub: () => match.stub === true,
      ask: ran && !ran.res ? null : ask,
    });
    if (decided.forget) vocab.forgetVocabulary(ev.session);
    vocab.addSeen(ev.session, AGENT, decided.seenIds);
    block = decided.block;
  }
  return {
    vocabulary: block?.text || "",
    served: block?.served || [],
    recall: ran?.text || "",
    recalled: Boolean(ran),
    requests,
    body_fields: ran?.fields || [],
  };
}

function onFile(ev) {
  ensureSession(ev.session, ev.start);
  const index = vocab.readVocabularyPaths(ev.session);
  if (!index) return { vocabulary: "", served: [] };
  const block = vocab.fileVocabularyBlock(index, ev.repo_ids, [ev.path], vocab.readSeen(ev.session, AGENT));
  if (block.text) vocab.addSeen(ev.session, AGENT, block.served);
  return { vocabulary: block.text, served: block.served };
}

// --- hook cost at the manifest caps ---------------------------------------------------

const COST_REPO = "costrepo00";
const CONSONANTS = "bcdfghjklmnpqrtvwxz";

/** A word of letters only for `i`, so the fold keeps it one token. */
function word(i) {
  let w = "";
  do {
    w += CONSONANTS[i % CONSONANTS.length];
    i = Math.floor(i / CONSONANTS.length);
  } while (i > 0);
  return `t${w}o`;
}

/** A version-1 manifest whose match file holds about `matchBytes` and whose paths file
 *  about `pathsBytes`: one term per distinct first word, each with a line and a file. */
function capManifest(matchBytes, pathsBytes) {
  const entries = [];
  const first = {};
  const paths = {};
  let size = 0;
  for (let i = 0; size < matchBytes; i++) {
    const name = `${word(i)} account`;
    const fileLine = `${name} — A term of the cost check, in the shape of a real one. Notes: Counted once per order line, in cents, and never for test orders.`;
    const line = `${fileLine} Code: ${COST_REPO}:orders/f${i}.py#Account${i}`;
    entries.push({ id: `entity_type/${name}`, has_refs: true, line, file_line: fileLine, tokens: 45, file_tokens: 35 });
    const key = { rest: ["account"], code_only: false, entry: i, alias: "" };
    first[word(i)] = [key];
    size += JSON.stringify({ id: entries[i].id, line }).length + JSON.stringify(key).length + word(i).length + 6;
  }
  for (let i = 0, psize = 0; i < entries.length && psize < pathsBytes; i++) {
    const at = `${COST_REPO}:orders/f${i}.py`;
    paths[at] = [i];
    psize += at.length + 2 * String(i).length + 8 + JSON.stringify({ id: entries[i].id, file_line: entries[i].file_line }).length;
  }
  return { version: 1, label: vocab.LABEL, lead: vocab.LEAD, entries, first, paths, complete: true, prompt_tokens: 250 };
}

// The main thread's CPU where node reports it (22 and later): the process's also counts
// the collector's and the compiler's threads, which a busy machine inflates.
const usage = process.threadCpuUsage ? () => process.threadCpuUsage() : () => process.cpuUsage();

/** The mean CPU milliseconds of one call of `fn`, user and system, over `runs` calls
 *  after a first one: the clock counts in scheduler ticks, so a batch is timed whole. */
function measure(runs, fn) {
  fn();
  const before = usage();
  for (let i = 0; i < runs; i++) fn();
  const after = usage();
  return (after.user - before.user + after.system - before.system) / 1000 / runs;
}

function onCost(ev) {
  const session = "hook-cost";
  vocab.writeVocabulary(session, capManifest(ev.match_bytes, ev.paths_bytes));
  let match = null;
  const parse = measure(ev.runs, () => {
    match = vocab.readVocabularyMatch(session);
  });
  // Prose whose every word probes the index and matches nothing: the match's worst case.
  const words = [];
  for (let i = 0; words.join(" ").length < ev.prompt_chars; i++) words.push(i % 3 ? word(i * 7) : "ledger");
  const prompt = words.join(" ").slice(0, ev.prompt_chars);
  const matched = measure(ev.runs, () => vocab.matchPrompt(match, prompt));
  const file = measure(ev.runs, () => {
    const index = vocab.readVocabularyPaths(session);
    vocab.fileVocabularyBlock(index, [COST_REPO], ["orders/f7.py"], []);
  });
  const bytes = (kind) => fs.statSync(state.sessionStatePath(kind, session)).size;
  return {
    prompt_parse_ms: parse,
    match_ms: matched,
    file_ms: file,
    match_bytes: bytes("vocabulary-match"),
    paths_bytes: bytes("vocabulary-paths"),
  };
}

const HANDLERS = { start: onStart, prompt: onPrompt, file: onFile, cost: onCost };

for (;;) {
  const ev = await read();
  try {
    const handler = HANDLERS[ev.op];
    if (!handler) throw new Error(`unknown op ${ev.op}`);
    write({ result: await handler(ev) });
  } catch (e) {
    write({ error: String(e?.stack || e) });
  }
}
