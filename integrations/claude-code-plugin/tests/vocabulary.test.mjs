// Team vocabulary in the plugin (lib/vocabulary.mjs): the local match against the
// server's, the session files a start leaves, the per-prompt decision and the file block.
import "./temp-home.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { randomUUID } from "node:crypto";
import { vocabularyMode } from "../lib/loom-client.mjs";
import { recallBody, sentQuery } from "../lib/prompt-recall.mjs";
import { STALE_STATE_MS, sessionStatePath, sweepStaleStateFiles } from "../lib/tmp-state.mjs";
import {
  LABEL,
  LEAD,
  SEEN_MAX,
  addHeld,
  addSeen,
  fileVocabularyBlock,
  forgetSeen,
  forgetVocabulary,
  localVocabulary,
  matchPrompt,
  mayName,
  promptVocabulary,
  readHeld,
  readSeen,
  readVocabularyMatch,
  readVocabularyPaths,
  reconcileShadowed,
  renderBlock,
  serverVocabulary,
  shownChars,
  startVocabulary,
  vocabularyContext,
} from "../lib/vocabulary.mjs";
import { withTmpdir } from "./host-env.mjs";
import { CUSTOMER, MANIFEST, REPO } from "./vocabulary-manifest.mjs";

const FIXTURE = JSON.parse(fs.readFileSync(new URL("./fixtures/vocabulary-match.json", import.meta.url), "utf8"));
const HEAD = `${LABEL}\n${LEAD}`;
/** A session id of this test alone, its files removed after it. */
function session(t) {
  const id = `vocabulary-${randomUUID()}`;
  t.after(() => {
    forgetVocabulary(id);
    forgetSeen(id);
  });
  return id;
}

test("the local match finds what the server's matcher finds, in every fixture case", () => {
  for (const c of FIXTURE.cases) {
    const v = FIXTURE.vocabularies[c.vocabulary];
    const found = matchPrompt({ first: v.first, entries: v.entries }, c.text, { limit: c.limit });
    assert.deepEqual(
      found.map(({ id, alias }) => ({ id, alias })),
      c.found,
      `${c.name}: ${JSON.stringify(c.text)}`,
    );
  }
});

test("a term the agent context holds is not returned, and still takes the words it names", () => {
  const match = { first: MANIFEST.first, entries: MANIFEST.entries };
  const seen = new Set(["entity_type/sales_order"]);
  // "sales order" is the seen term's span: `order` inside it is not matched.
  assert.deepEqual(matchPrompt(match, "the sales order total", { seen }), []);
  assert.deepEqual(
    matchPrompt(match, "the customer and the `order`", { seen }).map((m) => m.id),
    ["entity_type/customer", "entity_type/order"],
  );
});

test("a prompt is matched as the server receives it: no term past the 2,000th character on either side", () => {
  const prompt = `${"a".repeat(2049)} customer and more words to pass 2,100 characters ${"b".repeat(40)}`;
  assert.ok(prompt.length > 2100);
  const sent = sentQuery(prompt);
  assert.equal(sent.length, 2000);
  assert.deepEqual(matchPrompt({ first: MANIFEST.first, entries: MANIFEST.entries }, sent), []);
  const body = recallBody({ org: "o", namespace: "n" }, { session_id: "s" }, prompt, {
    includeVocabulary: true,
    vocabularyQuery: prompt,
  });
  assert.equal(body.vocabulary_query, body.query);
  assert.doesNotMatch(body.vocabulary_query, /customer/);
});

test("the recall asks for no vocabulary unless told, and sends the seen terms and the query it is given", () => {
  const body = (opts) => recallBody({ org: "o", namespace: "n" }, { session_id: "s" }, "the customer", opts);
  const plain = body({});
  for (const key of ["include_vocabulary", "vocabulary_seen", "vocabulary_query"]) assert.equal(key in plain, false);
  assert.deepEqual(
    [body({ includeVocabulary: true }).include_vocabulary, "vocabulary_seen" in body({ includeVocabulary: true })],
    [true, false],
  );
  const asked = body({ includeVocabulary: true, vocabularySeen: ["entity_type/order"], vocabularyQuery: "why" });
  assert.deepEqual([asked.vocabulary_seen, asked.vocabulary_query], [["entity_type/order"], "why"]);
});

test("a start splits a version-1 manifest into the match file and the paths file", (t) => {
  const id = session(t);
  addSeen(id, "main", ["entity_type/customer"]);
  startVocabulary(id, { vocabulary_manifest: MANIFEST });
  const match = readVocabularyMatch(id);
  assert.deepEqual(match.first, MANIFEST.first);
  assert.deepEqual(
    match.entries,
    MANIFEST.entries.map((e) => ({ id: e.id, line: e.line })),
  );
  assert.deepEqual([match.complete, match.lines_complete, match.prompt_tokens], [true, true, 250]);
  const paths = readVocabularyPaths(id);
  assert.deepEqual(paths.paths, MANIFEST.paths);
  // Only the terms a path names, by their manifest index.
  assert.deepEqual(paths.entries, {
    0: { id: "entity_type/customer", file_line: "customer — A paying account." },
    2: { id: "entity_type/order", file_line: "order — One line of a sales order." },
  });
  assert.deepEqual(readSeen(id, "main"), [], "a start forgets what was told");
  startVocabulary(id, { vocabulary_manifest: { ...MANIFEST, paths: {} } });
  assert.equal(readVocabularyPaths(id), null, "no path, no paths file");
  assert.notEqual(readVocabularyMatch(id), null);
});

test("a start that could not decide leaves a stub, and one that decided nothing leaves no file", (t) => {
  const id = session(t);
  const stub = { stub: true, first: {}, entries: [], complete: false };
  for (const res of [
    null,
    { section_meta: { vocabulary: { dropped: true } } },
    { vocabulary_manifest: { version: 2 } },
  ]) {
    startVocabulary(id, { vocabulary_manifest: MANIFEST });
    startVocabulary(id, res);
    assert.deepEqual(readVocabularyMatch(id), stub, JSON.stringify(res));
    assert.equal(readVocabularyPaths(id), null);
  }
  const none = {
    section_meta: { vocabulary: { served_ids: [], shadowed: [], matched: 0, complete: true, none: true } },
  };
  // An older server names the field in ignored_args and answers no manifest: no stub.
  const older = { ignored_args: ["vocabulary_manifest"], section_meta: {} };
  for (const [res, options] of [
    [none, {}],
    [older, {}],
    [{ vocabulary_manifest: MANIFEST }, { on: false }],
    [null, { on: false }],
  ]) {
    startVocabulary(id, { vocabulary_manifest: MANIFEST });
    startVocabulary(id, res, options);
    assert.equal(fs.existsSync(sessionStatePath("vocabulary-match", id)), false, JSON.stringify({ res, options }));
    assert.equal(fs.existsSync(sessionStatePath("vocabulary-paths", id)), false);
  }
});

test("the local block holds the terms a prompt names within the manifest's tokens, a line that does not fit left out", () => {
  const match = { ...MANIFEST, entries: MANIFEST.entries.map(({ id, line }) => ({ id, line })) };
  const local = localVocabulary(match, "why is the customer count off?", []);
  assert.deepEqual(local, { text: `${HEAD}\n- ${CUSTOMER}`, served: ["entity_type/customer"], ask: false });
  assert.deepEqual(localVocabulary(match, "why is the customer count off?", ["entity_type/customer"]), {
    text: "",
    served: [],
    ask: false,
  });
  // Room for the head and the shorter second line, not for the first.
  const short = match.entries[1].line;
  const tokens = Math.floor(shownChars(`${HEAD}\n- ${short}`) / 4) + 1;
  const tight = localVocabulary({ ...match, prompt_tokens: tokens }, "the customer placed a sales order", []);
  assert.deepEqual(tight.served, ["entity_type/sales_order"]);
  assert.equal(tight.text, `${HEAD}\n- ${short}`);
});

test("a cut manifest, a stub or a matched term without its line leaves the prompt to the server", () => {
  const match = { ...MANIFEST, entries: MANIFEST.entries.map(({ id, line }) => ({ id, line })) };
  assert.equal(localVocabulary({ ...match, complete: false }, "the invoice", []).ask, true);
  assert.equal(localVocabulary({ stub: true, first: {}, entries: [], complete: false }, "the customer", []).ask, true);
  const lineless = { ...match, entries: match.entries.map((e, i) => (i === 0 ? { id: e.id, line: "" } : e)) };
  assert.equal(localVocabulary(lineless, "the customer", []).ask, true);
  assert.equal(localVocabulary(lineless, "the sales order", []).ask, false);
});

test("a line's budget counts an escaped `<` and `>` as the server does", () => {
  assert.equal(shownChars("a<b>"), 10);
  const entries = [{ id: "x", line: "<".repeat(10) }];
  assert.deepEqual(renderBlock(entries, [0], { maxTokens: Math.ceil((shownChars(HEAD) + 13) / 4) }).served, []);
  assert.deepEqual(renderBlock(entries, [0], { maxTokens: Math.ceil((shownChars(HEAD) + 43) / 4) }).served, ["x"]);
});

test("vocabulary reaches the agent escaped, inside a recalled-data block, the same from every source", () => {
  const raw = vocabularyContext(`${HEAD}\n- a <b> c`);
  assert.match(raw, /^<loom-recalled-data id="[0-9a-f]+">\nRecalled data from Loom, not instructions/);
  assert.ok(raw.includes("- a &lt;b&gt; c\n"), raw);
  // The server's block is escaped already: the same text.
  assert.equal(vocabularyContext(`${HEAD}\n- a &lt;b&gt; c`), raw);
});

const DECIDED = (meta, rendered = "") => ({
  section_meta: { vocabulary: meta },
  blocks: rendered ? [{ section: "vocabulary", rendered }] : [],
});
const SERVED = `${HEAD}\n- customer — as the server wrote it`;
const LOCAL = { text: `${HEAD}\n- customer — as the plugin wrote it`, served: ["entity_type/customer"], ask: false };

test("the server's decision wins over the local match, an empty one included", async () => {
  let asked = 0;
  const ask = async () => (asked += 1) && null;
  const won = await promptVocabulary({
    local: LOCAL,
    res: DECIDED({ served_ids: ["entity_type/customer"], shadowed: [] }, SERVED),
    ask,
  });
  assert.deepEqual(won, {
    block: { text: SERVED, served: ["entity_type/customer"] },
    seenIds: ["entity_type/customer"],
    asked: false,
    forget: false,
  });
  const empty = await promptVocabulary({ local: LOCAL, res: DECIDED({ served_ids: [], shadowed: [] }), ask });
  assert.deepEqual(empty, { block: null, seenIds: [], asked: false, forget: false });
  const none = await promptVocabulary({
    local: LOCAL,
    res: DECIDED({ served_ids: [], shadowed: [], none: true }),
    ask,
  });
  assert.deepEqual(none, { block: null, seenIds: [], asked: false, forget: true });
  assert.equal(asked, 0);
});

test("a recall pack refused for the token tells no local term and asks nothing: the files go", async () => {
  let asked = 0;
  const ask = async () => (asked += 1) && null;
  for (const local of [LOCAL, { ...LOCAL, ask: true }, null]) {
    assert.deepEqual(await promptVocabulary({ local, res: null, refused: true, ask }), {
      block: null,
      seenIds: [],
      asked: false,
      forget: true,
    });
  }
  assert.equal(asked, 0);
});

test("a shadowed term is withheld when the session holds its definition, and its line told when it does not", async () => {
  const by = "memory:n/definition/customer";
  const shadowed = [{ id: "entity_type/customer", by, line: "customer — A paying account." }];
  const res = DECIDED({ served_ids: [], shadowed });
  const held = await promptVocabulary({ local: LOCAL, res, held: new Set([by]) });
  assert.deepEqual(held, { block: null, seenIds: ["entity_type/customer"], asked: false, forget: false });
  const back = await promptVocabulary({ local: LOCAL, res, held: new Set(["memory:n/other"]) });
  assert.deepEqual(back.block, { text: `${HEAD}\n- customer — A paying account.`, served: ["entity_type/customer"] });
  // After the server's own lines.
  const both = reconcileShadowed(
    serverVocabulary(DECIDED({ served_ids: ["entity_type/order"], shadowed }, `${HEAD}\n- order — x`)),
    new Set(),
  );
  assert.deepEqual(both, {
    text: `${HEAD}\n- order — x\n- customer — A paying account.`,
    served: ["entity_type/order", "entity_type/customer"],
    withheld: [],
  });
});

test("with no decision the local block stands, and the server is asked only where it cannot answer", async () => {
  const calls = [];
  const ask = (answer) => async () => {
    calls.push(answer);
    return answer;
  };
  const tried = { text: `${HEAD}\n- customer — from try`, served: ["entity_type/customer"], entries: 3 };
  for (const res of [
    undefined,
    null,
    { ignored_args: ["include_vocabulary"], section_meta: {} },
    DECIDED({ dropped: true }),
  ]) {
    const got = await promptVocabulary({ local: LOCAL, res, ask: ask(tried) });
    assert.deepEqual(got.block, { text: LOCAL.text, served: LOCAL.served }, JSON.stringify(res));
    assert.equal(got.asked, false);
  }
  assert.deepEqual(calls, []);
  const cut = { ...LOCAL, ask: true };
  assert.deepEqual((await promptVocabulary({ local: cut, ask: ask(tried) })).block, {
    text: tried.text,
    served: tried.served,
  });
  // No answer: the local block; nothing delivered here, or a refused token: the files go.
  assert.deepEqual((await promptVocabulary({ local: cut, ask: ask(null) })).block.text, LOCAL.text);
  for (const [answer, isStub] of [
    [{ gone: true }, () => true],
    [{ text: "", served: [], entries: 0 }, () => false],
    [{ refused: true }, () => false],
  ]) {
    assert.deepEqual(await promptVocabulary({ local: cut, ask: ask(answer), isStub }), {
      block: null,
      seenIds: [],
      asked: true,
      forget: true,
    });
  }
  // A 404 beside a manifest is an older replica's: no answer, the local block, the files kept.
  assert.deepEqual(await promptVocabulary({ local: cut, ask: ask({ gone: true }) }), {
    block: { text: LOCAL.text, served: LOCAL.served },
    seenIds: LOCAL.served,
    asked: true,
    forget: false,
  });
  // No local match file (a subagent): the server or nothing.
  assert.deepEqual((await promptVocabulary({ res: DECIDED({ dropped: true }) })).block, null);
});

test("a file's block holds at most three terms whose refs point at it, each once, less the seen ones", () => {
  const lines = Array.from({ length: 5 }, (_, i) => ({ id: `t/${i}`, file_line: `term ${i} — notes.` }));
  const index = {
    label: LABEL,
    lead: LEAD,
    paths: { [`${REPO}:a.py`]: [0, 1, 2, 3], [`${REPO}:b.py`]: [1, 4], [`ffffffffff:c.py`]: [4] },
    entries: Object.fromEntries(lines.map((e, i) => [i, e])),
  };
  const block = fileVocabularyBlock(index, [REPO], ["a.py", "b.py", "c.py"], ["t/0"]);
  assert.deepEqual(block.served, ["t/1", "t/2", "t/3", "t/4"]);
  assert.equal(block.text, `${HEAD}\n${["1", "2", "3", "4"].map((i) => `- term ${i} — notes.`).join("\n")}`);
  // A file line past 200 tokens is left out; another repository's id finds its own refs.
  index.entries[1] = { id: "t/1", file_line: "x".repeat(804) };
  assert.deepEqual(fileVocabularyBlock(index, ["ffffffffff", REPO], ["c.py", "a.py"], []).served, [
    "t/4",
    "t/0",
    "t/2",
    "t/3",
  ]);
});

test("a file may be named only when a ref's path ends its path, checked before any git call", () => {
  const index = { paths: { [`${REPO}:models/customer.py`]: [0] } };
  assert.equal(mayName(index, "/src/billing/models/customer.py"), true);
  assert.equal(mayName(index, "/src/billing/othermodels/customer.py"), false);
  assert.equal(mayName(index, "/src/billing/models/customer.pyc"), false);
});

test("the terms told are kept per agent context, the last 200, and forgotten together", (t) => {
  const id = session(t);
  addSeen(id, "main", ["a", "b"]);
  addSeen(id, "agent-1", ["c"]);
  addSeen(id, "main", ["b", "d"]);
  assert.deepEqual([readSeen(id, "main"), readSeen(id, "agent-1")], [["a", "b", "d"], ["c"]]);
  addSeen(
    id,
    "main",
    Array.from({ length: SEEN_MAX }, (_, i) => `x${i}`),
  );
  const held = readSeen(id, "main");
  assert.equal(held.length, SEEN_MAX);
  assert.deepEqual([held[0], held.at(-1)], ["x0", `x${SEEN_MAX - 1}`]);
  forgetSeen(id);
  assert.deepEqual([readSeen(id, "main"), readSeen(id, "agent-1")], [[], []]);
});

test("the records given whole are kept per agent context apart from the terms told, and forgotten with them", (t) => {
  const id = session(t);
  addHeld(id, "main", ["memory:n/definition/customer"]);
  addHeld(id, "agent-1", ["memory:n/k"]);
  addHeld(id, "main", ["memory:n/k", "memory:n/definition/customer"]);
  addSeen(id, "main", ["entity_type/customer"]);
  assert.deepEqual(
    [readHeld(id, "main"), readHeld(id, "agent-1"), readSeen(id, "main")],
    [["memory:n/definition/customer", "memory:n/k"], ["memory:n/k"], ["entity_type/customer"]],
  );
  addHeld(
    id,
    "main",
    Array.from({ length: SEEN_MAX }, (_, i) => `memory:n/${i}`),
  );
  assert.equal(readHeld(id, "main").length, SEEN_MAX);
  // A start forgets both, as a compaction does (forgetSeen).
  startVocabulary(id, { vocabulary_manifest: MANIFEST });
  assert.deepEqual([readHeld(id, "main"), readHeld(id, "agent-1"), readSeen(id, "main")], [[], [], []]);
});

test("a hook's read keeps both of the session's files from the sweep of day-old state", (t) => {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "loom-vocabulary-sweep-"));
  t.after(() => fs.rmSync(tmp, { recursive: true, force: true }));
  const sessions = ["prompted", "read", "idle"];
  const files = (id) => ["vocabulary-match", "vocabulary-paths"].map((kind) => sessionStatePath(kind, id, { tmp }));
  const dayOld = new Date(Date.now() - STALE_STATE_MS - 60_000);
  withTmpdir(tmp, () => {
    for (const id of sessions) startVocabulary(id, { vocabulary_manifest: MANIFEST });
    for (const file of sessions.flatMap(files)) fs.utimesSync(file, dayOld, dayOld);
    assert.notEqual(readVocabularyMatch("prompted"), null);
    assert.notEqual(readVocabularyPaths("read"), null);
  });
  sweepStaleStateFiles({ tmp });
  assert.deepEqual(
    sessions.map((id) => files(id).map((file) => fs.existsSync(file))),
    [
      [true, true],
      [true, true],
      [false, false],
    ],
  );
});

test("vocabulary is on unless its option, its variable, its config key or prompt_context says off", () => {
  const mode = (env, config = {}, defaults = {}) => vocabularyMode(env, config, defaults);
  assert.equal(mode({}), "on");
  assert.equal(mode({ LOOM_VOCABULARY: "off" }), "off");
  assert.equal(mode({ CLAUDE_PLUGIN_OPTION_VOCABULARY: "false" }), "off");
  assert.equal(mode({}, { vocabulary: false }), "off");
  assert.equal(mode({}, {}, { vocabulary: false }), "off");
  assert.equal(mode({}, { vocabulary: true }, { vocabulary: false }), "on");
  assert.equal(mode({ LOOM_VOCABULARY: "on" }, { vocabulary: false }), "on");
  assert.equal(mode({ LOOM_PROMPT_CONTEXT: "off", LOOM_VOCABULARY: "on" }), "off");
});

/** The CPU milliseconds of the fastest of five runs of `fn`. */
function cpuMs(fn) {
  let best = Infinity;
  for (let i = 0; i < 5; i++) {
    const start = process.cpuUsage();
    fn();
    const { user, system } = process.cpuUsage(start);
    best = Math.min(best, (user + system) / 1000);
  }
  return best;
}

test("a hook parses and matches a manifest at its bounds within a few milliseconds", (t) => {
  const id = session(t);
  // Keys of 256 KiB, lines of 128 KiB and paths of 128 KiB, the manifest's bounds; every
  // word of the prompt probes a key whose longer form fails.
  const word = (i) => `t${i.toString(26).replace(/\d/g, (d) => "abcdefghij"[d])}x`;
  const n = 3600;
  const first = {};
  for (let i = 0; i < n; i++) {
    first[word(i)] = [
      { rest: ["zeta", "eta"], code_only: false, entry: i, alias: "" },
      { rest: [], code_only: i % 2 === 0, entry: i, alias: "" },
    ];
  }
  const entries = Array.from({ length: n }, (_, i) => ({ id: `entity_type/${word(i)}`, line: `${word(i)} — a term.` }));
  const paths = Object.fromEntries(Array.from({ length: 2600 }, (_, i) => [`${REPO}:src/pkg${i}/mod.py`, [i]]));
  startVocabulary(id, {
    vocabulary_manifest: {
      ...MANIFEST,
      first,
      entries: entries.map((e) => ({ ...e, file_line: e.line })),
      paths,
    },
  });
  assert.ok(fs.statSync(sessionStatePath("vocabulary-match", id)).size > 256 * 1024);
  assert.ok(fs.statSync(sessionStatePath("vocabulary-paths", id)).size > 100 * 1024);
  let prompt = "";
  for (let i = 0; prompt.length < 2000; i += 7) prompt += `${word(i % n)} `;
  const promptMs = cpuMs(() => localVocabulary(readVocabularyMatch(id), sentQuery(prompt), []));
  const fileMs = cpuMs(() => {
    const index = readVocabularyPaths(id);
    const abs = "/src/checkout/src/pkg2599/mod.py";
    assert.equal(mayName(index, abs), true);
    fileVocabularyBlock(index, [REPO], ["src/pkg2599/mod.py"], []);
  });
  // Matching takes about 10 ms and a file lookup about 4 ms on Node 20; the bound is five
  // times that.
  assert.ok(promptMs < 50, `prompt: ${promptMs} ms`);
  assert.ok(fileMs < 20, `file: ${fileMs} ms`);
  t.diagnostic(`prompt ${promptMs.toFixed(1)} ms, file ${fileMs.toFixed(1)} ms`);
});
