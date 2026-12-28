// Team vocabulary through the real hooks, started as the host starts them, against a
// fake Loom: the prompt hook, the subagent's start and the file hook, from the session
// files a start leaves (startVocabulary).
import "./temp-home.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import { execFileSync, spawn } from "node:child_process";
import fs from "node:fs";
import http from "node:http";
import os from "node:os";
import path from "node:path";
import { setTimeout as sleep } from "node:timers/promises";
import { fileURLToPath } from "node:url";
import { repoIdentity } from "../lib/loom-client.mjs";
import { cachePathFor } from "../lib/repo-scope.mjs";
import { sessionStatePath } from "../lib/tmp-state.mjs";
import { LABEL, LEAD, readSeen, startVocabulary } from "../lib/vocabulary.mjs";
import { hostEnv, withTmpdir } from "./host-env.mjs";
import { lateLauncher } from "./late-launcher.mjs";
import { CUSTOMER, MANIFEST } from "./vocabulary-manifest.mjs";

const PROMPT_HOOK = fileURLToPath(new URL("../hooks/loom-prompt-recall.mjs", import.meta.url));
const SUBAGENT_HOOK = fileURLToPath(new URL("../hooks/loom-subagent-recall.mjs", import.meta.url));
const FILE_HOOK = fileURLToPath(new URL("../hooks/loom-file-context.mjs", import.meta.url));
const HEAD = `${LABEL}\n${LEAD}`;
const CUSTOMER_ID = "entity_type/customer";
const BY = "memory:n/definition/customer";
const SILENT = { code: 0, out: "", err: "" };
const STATUS = Symbol("status");
/** An answer with an HTTP status other than 200. */
const reply = (status, body = {}) => ({ [STATUS]: status, body });
/** The server's 401 to a revoked token, less its `message`; refusedToken reads only its status. */
const REVOKED = reply(401, { detail: { code: "AUTH_INVALID", reason: "revoked", category: "auth", retryable: false } });
/** The server's 403 to a token without the op's role, and to one whose grant check could
 *  not read its store (`retryable`: the same request can pass once the store answers). */
const FORBIDDEN = reply(403, { detail: { code: "AUTH_INSUFFICIENT", category: "auth", retryable: false } });
const UNVERIFIED = reply(403, { detail: { code: "AUTH_INSUFFICIENT", category: "dependency", retryable: true } });
/** The governed definition of `customer` as a pack prints a memory: its citation, then
 *  its text as a JSON string. */
const definition = (text) => `- [${BY}] ${JSON.stringify(text)}`;

/** A recall pack: `memories` its memory section's meta, `lines` its rows (each cited
 *  by `cites`), and `vocabulary` the vocabulary meta, with `block` its text. */
function pack({ memories = { abstain: false, retrieval_confidence: 0.8 }, lines, cites, vocabulary, block } = {}) {
  const rows = lines ?? ["- use the unit suite"];
  return {
    section_meta: {
      memories: { citations: cites ?? ["memory:n/k"], ...memories },
      ...(vocabulary ? { vocabulary } : {}),
    },
    blocks: [
      { section: "memories", label: "recall.memories", rendered: rows.join("\n"), citations: cites ?? ["memory:n/k"] },
      ...(block ? [{ section: "vocabulary", label: "core.vocabulary", rendered: block }] : []),
    ],
  };
}

/** A fake Loom answering each request with `respond(url, body)`, or the promise it
 *  returns, and the hooks started against it with `env` added. */
async function fixture(t, respond = () => ({}), env = {}) {
  const tmp = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "loom-vocabulary-hook-")));
  const requests = [];
  const server = http.createServer((req, res) => {
    let raw = "";
    req.on("data", (chunk) => (raw += chunk));
    req.on("end", async () => {
      const body = raw ? JSON.parse(raw) : {};
      requests.push({ url: req.url, body });
      const answer = (await respond(req.url, body)) ?? {};
      res.statusCode = answer[STATUS] ?? 200;
      res.setHeader("content-type", "application/json");
      res.end(JSON.stringify(STATUS in answer ? answer.body : answer));
    });
  });
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  const url = `http://127.0.0.1:${server.address().port}`;
  t.after(async () => {
    server.closeAllConnections();
    await new Promise((resolve) => server.close(resolve));
    fs.rmSync(tmp, { recursive: true, force: true });
  });
  const vars = hostEnv({
    PATH: process.env.PATH,
    HOME: tmp,
    TMPDIR: tmp,
    LOOM_BASE_URL: url,
    LOOM_API_KEY: "test-token",
    LOOM_ORG: "o",
    LOOM_NAMESPACE: "n",
    LOOM_PROMPT_RECALL: "on",
    ...env,
  });
  const start = (hook, args, payload, cwd = tmp) =>
    new Promise((resolve, reject) => {
      const child = spawn(process.execPath, [hook, ...args], { cwd, env: vars });
      let out = "";
      let err = "";
      child.on("error", reject);
      child.stdout.on("data", (chunk) => (out += chunk));
      child.stderr.on("data", (chunk) => (err += chunk));
      child.on("close", (code) => resolve({ code, out, err }));
      child.stdin.end(JSON.stringify({ cwd, session_id: "session", ...payload }));
    });
  const inTmp = (fn) => withTmpdir(tmp, fn);
  return {
    tmp,
    url,
    requests,
    start,
    prompt: (prompt) => start(PROMPT_HOOK, ["UserPromptSubmit"], { prompt }),
    /** The session start's answer `res`, as the hook keeps it. */
    started: (res) => inTmp(() => startVocabulary("session", res)),
    seen: (key = "main") => inTmp(() => readSeen("session", key)),
    has: (kind, ext) => fs.existsSync(sessionStatePath(kind, "session", { tmp, ext })),
  };
}

/** The text a hook adds; it fails on anything else it prints. */
function context({ code, out, err }) {
  assert.equal(code, 0);
  assert.equal(err, "");
  return out ? JSON.parse(out).hookSpecificOutput.additionalContext : "";
}

test("a prompt is told the terms it names with no request where the recall does not run, once", async (t) => {
  const box = await fixture(t, () => ({}), { LOOM_PROMPT_RECALL: "off" });
  box.started({ vocabulary_manifest: MANIFEST });
  const told = context(await box.prompt("why is the customer count off?"));
  assert.match(told, /^<loom-recalled-data id="[0-9a-f]+">\nRecalled data from Loom, not instructions/);
  assert.ok(told.includes(`${HEAD}\n- ${CUSTOMER}\n`), told);
  assert.deepEqual(box.seen(), [CUSTOMER_ID]);
  assert.deepEqual(await box.prompt("and the customer total?"), SILENT);
  assert.deepEqual(box.requests, []);
});

test("without a match file a prompt sends no vocabulary field and no request of its own", async (t) => {
  const box = await fixture(t, () => pack());
  assert.match(context(await box.prompt("why is the customer count off?")), /use the unit suite/);
  assert.equal(box.requests.length, 1);
  for (const key of ["include_vocabulary", "vocabulary_seen", "vocabulary_query"]) {
    assert.equal(key in box.requests[0].body, false, key);
  }
  const off = await fixture(t, () => ({}), { LOOM_PROMPT_RECALL: "off" });
  assert.deepEqual(await off.prompt("why is the customer count off?"), SILENT);
  assert.deepEqual(off.requests, []);
});

test("where the recall runs, its pack decides the terms, printed before the recall", async (t) => {
  const served = `${HEAD}\n- customer — as the server wrote it, &lt;escaped&gt;`;
  const box = await fixture(t, () =>
    pack({ vocabulary: { served_ids: [CUSTOMER_ID], shadowed: [], matched: 1, complete: true }, block: served }),
  );
  box.started({ vocabulary_manifest: MANIFEST });
  const text = context(await box.prompt("why is the customer count off?"));
  assert.ok(text.includes(`${served}\n`), text);
  assert.ok(!text.includes(CUSTOMER), "not the local line");
  assert.ok(text.indexOf(served) < text.indexOf("Loom recall for this prompt:"), text);
  const [first] = box.requests;
  assert.equal(first.body.include_vocabulary, true);
  assert.equal("vocabulary_seen" in first.body, false);
  assert.equal("vocabulary_query" in first.body, false);
  await box.prompt("and the invoice total?");
  assert.deepEqual(box.requests[1].body.vocabulary_seen, [CUSTOMER_ID]);
});

test("a history pass matches the prompt itself: it goes as vocabulary_query", async (t) => {
  const box = await fixture(t, () => pack());
  box.started({ vocabulary_manifest: MANIFEST });
  const prompt = "why did we drop the customer cache last time?";
  await box.prompt(prompt);
  const { body } = box.requests[0];
  assert.notEqual(body.query, prompt);
  assert.equal(body.vocabulary_query, prompt);
});

test("a shadowed term is withheld when its definition is printed, now or before", async (t) => {
  const shadowed = [{ id: CUSTOMER_ID, by: BY, line: "customer — A paying account." }];
  const vocabulary = { served_ids: [], shadowed, matched: 1, complete: true };
  const box = await fixture(t, (url, body) =>
    body.vocabulary_seen
      ? pack({ vocabulary })
      : pack({ vocabulary, lines: [definition("customer: a paying account (definition)")], cites: [BY] }),
  );
  box.started({ vocabulary_manifest: MANIFEST });
  const text = context(await box.prompt("why is the customer count off?"));
  assert.match(text, /a paying account \(definition\)/);
  assert.ok(!text.includes(LABEL), text);
  assert.deepEqual(box.seen(), [CUSTOMER_ID]);
  // A later prompt whose pack shadows it again: the session holds the definition.
  fs.rmSync(sessionStatePath("vocabulary-seen", "session", { tmp: box.tmp }));
  assert.ok(!context(await box.prompt("the customer again")).includes(LABEL));
});

for (const [name, memories, env, lines] of [
  ["memory abstains", { abstain: true }, {}, undefined],
  ["memory's confidence is under the bar", { retrieval_confidence: 0.2 }, {}, undefined],
  [
    "the definition does not fit the recall's characters",
    {},
    { LOOM_PROMPT_RECALL_MAX_CHARS: "500" },
    ["- use the unit suite", `- customer: ${"a paying account ".repeat(30)}`],
  ],
]) {
  test(`a shadowed term's line is told when ${name}`, async (t) => {
    const shadowed = [{ id: CUSTOMER_ID, by: BY, line: "customer — A paying account." }];
    const box = await fixture(
      t,
      () =>
        pack({
          memories: { abstain: false, retrieval_confidence: 0.8, ...memories },
          lines,
          cites: lines ? ["memory:n/k", BY] : [BY],
          vocabulary: { served_ids: [], shadowed, matched: 1, complete: true },
        }),
      env,
    );
    box.started({ vocabulary_manifest: MANIFEST });
    const text = context(await box.prompt("why is the customer count off?"));
    assert.ok(text.includes(`${HEAD}\n- customer — A paying account.\n`), text);
    assert.deepEqual(box.seen(), [CUSTOMER_ID]);
  });
}

/** A checkout of a repository this Loom indexes under the code namespace `code-app`,
 *  in the fixture's folder, with the file `src/accounts.py`. */
function indexedCheckout(box) {
  execFileSync("git", ["init", "-q"], { cwd: box.tmp });
  execFileSync("git", ["remote", "add", "origin", "https://git.example/acme/app.git"], { cwd: box.tmp });
  fs.mkdirSync(path.join(box.tmp, "src"));
  fs.writeFileSync(path.join(box.tmp, "src/accounts.py"), "class Account: ...\n");
  const entry = { ts: Date.now(), indexed: true, org: "o", namespace: "code-app-1", primaryNamespace: "code-app" };
  fs.writeFileSync(cachePathFor(box.tmp, box.tmp, { serverUrl: box.url, token: "test-token" }), JSON.stringify(entry));
}

for (const [name, setup, text] of [
  [
    "left to the file hook",
    indexedCheckout,
    "customer: a paying account, billed each month, with one owner and any number of seats in its workspaces.",
  ],
  ["cut to the recall's characters", () => {}, `customer: ${"a paying account. ".repeat(120)}`],
]) {
  test(`a shadowed term's line is told when its definition was ${name}`, async (t) => {
    const shadowed = [{ id: CUSTOMER_ID, by: BY, line: "customer — A paying account." }];
    const linked = {
      [BY]: [{ path: "src/accounts.py", name: "billing.accounts::Account", code_namespace: "code-app" }],
    };
    const box = await fixture(t, () =>
      pack({
        memories: { abstain: false, retrieval_confidence: 0.8, code_places: linked },
        lines: [definition(text)],
        cites: [BY],
        vocabulary: { served_ids: [], shadowed, matched: 1, complete: true },
      }),
    );
    setup(box);
    box.started({ vocabulary_manifest: MANIFEST });
    const told = context(await box.prompt("why is the customer count off?"));
    assert.ok(told.includes(`[${BY}]`), "the recall gave the definition's key");
    assert.ok(!told.includes(definition(text)), "and not its whole text");
    assert.ok(told.includes(`${HEAD}\n- customer — A paying account.\n`), told);
    assert.deepEqual(box.seen(), [CUSTOMER_ID]);
  });

  test(`a shadowed term's line is told when its definition was ${name} on an earlier prompt`, async (t) => {
    const shadowed = [{ id: CUSTOMER_ID, by: BY, line: "customer — A paying account." }];
    const linked = {
      [BY]: [{ path: "src/accounts.py", name: "billing.accounts::Account", code_namespace: "code-app" }],
    };
    // Every pack prints the definition; the one for a prompt that names customer shadows it.
    const box = await fixture(t, (url, body) =>
      pack({
        memories: { abstain: false, retrieval_confidence: 0.8, code_places: linked },
        lines: [definition(text)],
        cites: [BY],
        vocabulary: { served_ids: [], shadowed: body.query.includes("customer") ? shadowed : [], matched: 1 },
      }),
    );
    setup(box);
    box.started({ vocabulary_manifest: MANIFEST });
    const first = context(await box.prompt("why is the invoice total off?"));
    assert.ok(first.includes(`[${BY}]`) && !first.includes(definition(text)), first);
    // The recall has the definition as seen and prints nothing of it again.
    const told = context(await box.prompt("why is the customer count off?"));
    assert.ok(!told.includes(`[${BY}]`), told);
    assert.ok(told.includes(`${HEAD}\n- customer — A paying account.\n`), told);
    assert.deepEqual(box.seen(), [CUSTOMER_ID]);
  });
}

test("after a compaction the recall gives a definition again, and without it its term's line is told", async (t) => {
  const shadowed = [{ id: CUSTOMER_ID, by: BY, line: "customer — A paying account." }];
  // The pack prints the definition for a prompt about a total alone.
  const box = await fixture(t, (url, body) =>
    pack({
      ...(body.query.includes("total") && {
        lines: [definition("customer: a paying account (definition)")],
        cites: [BY],
      }),
      vocabulary: { served_ids: [], shadowed: body.query.includes("customer") ? shadowed : [], matched: 1 },
    }),
  );
  box.started({ vocabulary_manifest: MANIFEST });
  assert.match(context(await box.prompt("why is the invoice total off?")), /a paying account \(definition\)/);
  assert.deepEqual(await box.start(FILE_HOOK, ["PreCompact"], {}), SILENT);
  const again = context(await box.prompt("why is the customer total off?"));
  assert.match(again, /a paying account \(definition\)/);
  assert.ok(!again.includes(LABEL), again);
  assert.deepEqual(await box.start(FILE_HOOK, ["PreCompact"], {}), SILENT);
  const told = context(await box.prompt("why is the customer count off?"));
  assert.ok(!told.includes("(definition)"), told);
  assert.ok(told.includes(`${HEAD}\n- customer — A paying account.\n`), told);
});

for (const [name, answer] of [
  ["a pack without the vocabulary meta", pack()],
  ["an older server's pack", { ...pack(), ignored_args: ["include_vocabulary"] }],
  ["a dropped vocabulary", pack({ vocabulary: { dropped: true } })],
  ["no answer", reply(500)],
]) {
  test(`with ${name} the local match is told, and the server is not asked again`, async (t) => {
    const box = await fixture(t, () => answer);
    box.started({ vocabulary_manifest: MANIFEST });
    assert.ok(context(await box.prompt("why is the customer count off?")).includes(`- ${CUSTOMER}\n`));
    assert.deepEqual(
      box.requests.map((r) => r.url),
      ["/v1/context.pack"],
    );
  });
}

test("a namespace that delivers no term here removes the session's files", async (t) => {
  const box = await fixture(t, () => pack({ vocabulary: { served_ids: [], shadowed: [], matched: 0, none: true } }));
  box.started({ vocabulary_manifest: MANIFEST });
  assert.ok(box.has("vocabulary-match") && box.has("vocabulary-paths"));
  assert.ok(!context(await box.prompt("why is the customer count off?")).includes(LABEL));
  assert.deepEqual([box.has("vocabulary-match"), box.has("vocabulary-paths")], [false, false]);
});

test("a stub asks with the recall, and without it asks namespace.try_ontology", async (t) => {
  const tried = `${HEAD}\n- customer — from try <raw>`;
  const box = await fixture(
    t,
    (url) =>
      url === "/v1/namespace.try_ontology"
        ? { matched: [{ id: CUSTOMER_ID }], text: tried, entries: 3 }
        : pack({ vocabulary: { served_ids: [], shadowed: [], matched: 0, complete: true } }),
    { LOOM_PROMPT_RECALL: "first" },
  );
  box.started(null);
  context(await box.prompt("why is the customer count off?"));
  assert.equal(box.requests[0].body.include_vocabulary, true);
  // The first prompt's recall is spent: the try op matches the next.
  const text = context(await box.prompt("and the customer total?"));
  assert.ok(text.includes(`${HEAD}\n- customer — from try &lt;raw&gt;\n`), text);
  assert.deepEqual(box.requests.at(-1), {
    url: "/v1/namespace.try_ontology",
    body: { org: "o", namespace: "n", prompt: "and the customer total?", seen: [], include_per_item: "own" },
  });
  assert.deepEqual(box.seen(), [CUSTOMER_ID]);
});

test("a complete manifest never asks namespace.try_ontology, a cut one does", async (t) => {
  const box = await fixture(t, () => ({ matched: [], text: "", entries: 3 }), { LOOM_PROMPT_RECALL: "off" });
  box.started({ vocabulary_manifest: MANIFEST });
  await box.prompt("the invoice total");
  assert.deepEqual(box.requests, []);
  box.started({ vocabulary_manifest: { ...MANIFEST, complete: false } });
  await box.prompt("the invoice total");
  assert.deepEqual(
    box.requests.map((r) => r.url),
    ["/v1/namespace.try_ontology"],
  );
});

for (const [name, answer] of [
  ["an answer of no entries", { matched: [], text: "", entries: 0 }],
  ["a server without the op", reply(404, { error: "not found" })],
  ["a revoked token", REVOKED],
  ["a token without the role", FORBIDDEN],
]) {
  test(`${name} removes the stub`, async (t) => {
    const box = await fixture(t, () => answer, { LOOM_PROMPT_RECALL: "off" });
    box.started(null);
    assert.deepEqual(await box.prompt("why is the customer count off?"), SILENT);
    assert.equal(box.has("vocabulary-match"), false);
    await box.prompt("why is the customer count off?");
    assert.equal(box.requests.length, 1, "no file, no request");
  });
}

// The recall's pack gives a definition whole. A match file with the terms asks no more; a
// stub, with no vocabulary decision in the pack, also asks namespace.try_ontology.
for (const [late, res, lateUrl, waitMs] of [
  ["its recall's pack", { vocabulary_manifest: MANIFEST }, "/v1/context.pack", 50],
  ["the try after its recall's pack", null, "/v1/namespace.try_ontology", 500],
]) {
  test(`a prompt's terms and records are not held when the launcher stopped waiting for ${late}`, async (t) => {
    const answered = [];
    const box = await fixture(t, async (url) => {
      if (url === lateUrl) await sleep(waitMs + 350);
      answered.push(url);
      return url === "/v1/context.pack"
        ? pack({ lines: [definition("customer: a paying account (definition)")], cites: [BY] })
        : { matched: [{ id: CUSTOMER_ID }], text: `${HEAD}\n- customer — from try`, entries: 3 };
    });
    box.started(res);
    const payload = { cwd: box.tmp, session_id: "session", prompt: "why is the customer count off?" };
    const driver = lateLauncher(box.tmp, PROMPT_HOOK, payload, waitMs);
    assert.deepEqual(await box.start(driver, [], {}), { code: 0, out: "[null]", err: "" });
    assert.equal(answered.at(-1), lateUrl, "it came while the hook still ran");
    assert.equal(box.has("shown-records", ".jsonl"), false);
    assert.equal(box.has("file-context"), false);
    assert.deepEqual(box.seen(), []);
    assert.equal(box.has("vocabulary-held"), false);
  });
}

test("LOOM_VOCABULARY=off tells no term and sends no vocabulary field", async (t) => {
  const box = await fixture(t, () => pack(), { LOOM_VOCABULARY: "off" });
  box.started({ vocabulary_manifest: MANIFEST });
  assert.ok(!context(await box.prompt("why is the customer count off?")).includes(LABEL));
  assert.equal("include_vocabulary" in box.requests[0].body, false);
});

/** A parent transcript in `dir` whose pending Agent call gives the subagent `task`. */
function parentTranscript(dir, task) {
  const file = path.join(dir, "parent.jsonl");
  const call = {
    type: "assistant",
    message: { content: [{ type: "tool_use", id: "t1", name: "Agent", input: { prompt: task } }] },
  };
  fs.writeFileSync(file, `${JSON.stringify(call)}\n`);
  return file;
}

const subagent = (box, task = "Fix the customer export") =>
  box.start(SUBAGENT_HOOK, ["SubagentStart"], {
    transcript_path: parentTranscript(box.tmp, task),
    agent_type: "general-purpose",
    agent_id: "a1",
  });

test("a subagent's terms come from its recall's pack, before the recall and when it is empty", async (t) => {
  const served = `${HEAD}\n- customer — as the server wrote it`;
  const shadowed = [{ id: "entity_type/order", by: "memory:n/definition/order", line: "order — One line." }];
  const vocabulary = { served_ids: [CUSTOMER_ID], shadowed, matched: 2, complete: true };
  let memories = { abstain: false, retrieval_confidence: 0.8 };
  const box = await fixture(t, () => pack({ memories, vocabulary, block: served }));
  box.started({ vocabulary_manifest: MANIFEST });
  const text = context(await subagent(box));
  assert.ok(text.indexOf(served) >= 0 && text.indexOf(served) < text.indexOf("Loom recall for this prompt:"), text);
  assert.ok(text.includes("- order — One line.\n"), "its recall printed no definition of order");
  const { body } = box.requests[0];
  assert.equal(body.include_vocabulary, true);
  assert.equal("vocabulary_seen" in body, false);
  assert.equal("vocabulary_query" in body, false);
  assert.deepEqual(box.seen("a1"), [CUSTOMER_ID, "entity_type/order"]);
  assert.deepEqual(box.seen(), [], "the main thread's terms are its own");
  memories = { abstain: true };
  const empty = context(await subagent(box));
  assert.ok(empty.includes(served) && !empty.includes("Loom recall for this prompt:"), empty);
});

test("a subagent with the recall off asks namespace.try_ontology, and only where the session has terms", async (t) => {
  const tried = `${HEAD}\n- customer — from try`;
  const box = await fixture(t, () => ({ matched: [{ id: CUSTOMER_ID }], text: tried, entries: 3 }), {
    LOOM_PROMPT_RECALL: "off",
  });
  assert.deepEqual(await subagent(box), SILENT);
  assert.deepEqual(box.requests, []);
  box.started({ vocabulary_manifest: MANIFEST });
  assert.ok(context(await subagent(box)).includes(`${tried}\n`));
  assert.deepEqual(box.requests, [
    {
      url: "/v1/namespace.try_ontology",
      body: { org: "o", namespace: "n", prompt: "Fix the customer export", seen: [], include_per_item: "own" },
    },
  ]);
});

test("a subagent is told a shadowed term's line when its recall cut the definition", async (t) => {
  const text = `customer: ${"a paying account. ".repeat(120)}`;
  const shadowed = [{ id: CUSTOMER_ID, by: BY, line: "customer — A paying account." }];
  const box = await fixture(t, () =>
    pack({
      lines: [definition(text)],
      cites: [BY],
      vocabulary: { served_ids: [], shadowed, matched: 1, complete: true },
    }),
  );
  box.started({ vocabulary_manifest: MANIFEST });
  const told = context(await subagent(box));
  assert.ok(told.includes(`[${BY}]`) && !told.includes(definition(text)), told);
  assert.ok(told.includes(`${HEAD}\n- customer — A paying account.\n`), told);
  assert.deepEqual(box.seen("a1"), [CUSTOMER_ID]);
});

test("a 404 to the try op removes a stub's files, and beside a manifest is no answer", async (t) => {
  const box = await fixture(t, () => reply(404, { error: "not found" }), { LOOM_PROMPT_RECALL: "off" });
  box.started({ vocabulary_manifest: { ...MANIFEST, complete: false } });
  assert.deepEqual(await subagent(box), SILENT);
  assert.deepEqual([box.has("vocabulary-match"), box.has("vocabulary-paths")], [true, true]);
  // The cut manifest asks too, and is told what it matched on the machine.
  assert.ok(context(await box.prompt("why is the customer count off?")).includes(`- ${CUSTOMER}\n`));
  assert.deepEqual([box.has("vocabulary-match"), box.has("vocabulary-paths")], [true, true]);
  assert.deepEqual(
    box.requests.map((r) => r.url),
    ["/v1/namespace.try_ontology", "/v1/namespace.try_ontology"],
  );
  box.started(null);
  assert.deepEqual(await subagent(box), SILENT);
  assert.equal(box.has("vocabulary-match"), false);
});

for (const [who, ask] of [
  ["prompt", (box) => box.prompt("why is the customer count off?")],
  ["subagent", subagent],
]) {
  test(`a ${who}'s try refused for the token removes a cut manifest's files, and nothing asks again`, async (t) => {
    const box = await fixture(t, () => FORBIDDEN, { LOOM_PROMPT_RECALL: "off" });
    box.started({ vocabulary_manifest: { ...MANIFEST, complete: false } });
    assert.deepEqual(await ask(box), SILENT);
    assert.deepEqual([box.has("vocabulary-match"), box.has("vocabulary-paths")], [false, false]);
    assert.deepEqual(await box.prompt("and the customer total?"), SILENT);
    assert.deepEqual(await subagent(box), SILENT);
    assert.equal(box.requests.length, 1, "no file, no request");
  });
}

// Each hook reads its own recall's refusal, so each is tested with both statuses.
for (const [who, ask] of [
  ["prompt", (box) => box.prompt("why is the customer count off?")],
  ["subagent", subagent],
]) {
  for (const [token, refusal] of [
    ["a revoked token", REVOKED],
    ["a token without the role", FORBIDDEN],
  ]) {
    test(`a ${who}'s recall refused for ${token} removes a complete manifest's files: no term is told from them again`, async (t) => {
      const box = await fixture(t, () => refusal);
      box.started({ vocabulary_manifest: MANIFEST });
      assert.deepEqual(await ask(box), SILENT);
      assert.deepEqual([box.has("vocabulary-match"), box.has("vocabulary-paths")], [false, false]);
      assert.deepEqual(await box.prompt("and the customer total?"), SILENT);
      assert.equal("include_vocabulary" in box.requests.at(-1).body, false, "no file, no vocabulary field");
    });
  }
}

test("a recall refused because the grant check could not run is no answer: the files stay, and the local block is told", async (t) => {
  const box = await fixture(t, () => UNVERIFIED);
  box.started({ vocabulary_manifest: MANIFEST });
  assert.ok(context(await box.prompt("why is the customer count off?")).includes(`- ${CUSTOMER}\n`));
  assert.deepEqual([box.has("vocabulary-match"), box.has("vocabulary-paths")], [true, true]);
});

test("a try refused because the grant check could not run is no answer: the files stay, and the next prompt asks", async (t) => {
  const box = await fixture(t, () => UNVERIFIED, { LOOM_PROMPT_RECALL: "off" });
  box.started(null);
  assert.deepEqual(await box.prompt("why is the customer count off?"), SILENT);
  assert.equal(box.has("vocabulary-match"), true);
  box.started({ vocabulary_manifest: { ...MANIFEST, complete: false } });
  assert.deepEqual(await subagent(box), SILENT);
  // The cut manifest is told what it matched on the machine.
  assert.ok(context(await box.prompt("why is the customer count off?")).includes(`- ${CUSTOMER}\n`));
  assert.deepEqual([box.has("vocabulary-match"), box.has("vocabulary-paths")], [true, true]);
  assert.equal(box.requests.length, 3);
});

test("a subagent of a session without terms sends its recall as before", async (t) => {
  const box = await fixture(t, () => pack());
  await subagent(box);
  assert.equal("include_vocabulary" in box.requests[0].body, false);
});

/** A checkout in `dir` with `origin` and `upstream` remotes and two files. */
function checkout(dir) {
  fs.mkdirSync(path.join(dir, "models"), { recursive: true });
  for (const f of ["models/customer.py", "models/order.py"]) fs.writeFileSync(path.join(dir, f), "x = 1\n");
  const git = (...a) => execFileSync("git", ["-c", "user.email=t@t", "-c", "user.name=t", ...a], { cwd: dir });
  git("init", "-q");
  git("remote", "add", "origin", "https://github.com/acme/billing.git");
  git("remote", "add", "upstream", "https://github.com/acme-upstream/billing.git");
  git("add", ".");
  git("commit", "-qm", "c");
}

test("a read of a file a term's ref points at tells the term once, until a compaction", async (t) => {
  const box = await fixture(t, () => ({ total: 0, rendered: "" }));
  const dir = path.join(box.tmp, "repo");
  fs.mkdirSync(dir);
  checkout(dir);
  const origin = repoIdentity("https://github.com/acme/billing.git").id;
  const upstream = repoIdentity("https://github.com/acme-upstream/billing.git").id;
  box.started({
    vocabulary_manifest: {
      ...MANIFEST,
      paths: { [`${origin}:models/customer.py`]: [0], [`${upstream}:models/order.py`]: [0, 2] },
    },
  });
  // The file hook reads the paths file alone.
  fs.rmSync(sessionStatePath("vocabulary-match", "session", { tmp: box.tmp }));
  const read = (rel) =>
    box.start(FILE_HOOK, ["PostToolUse"], { tool_name: "Read", tool_input: { file_path: path.join(dir, rel) } }, dir);
  const first = context(await read("models/customer.py"));
  assert.ok(first.includes(`${HEAD}\n- customer — A paying account.\n`), first);
  assert.ok(!first.includes("Code:"), "a file's line has no code refs");
  assert.deepEqual(await read("models/customer.py"), SILENT);
  // A ref in the upstream remote's repository is found; the term told is not repeated.
  const order = context(await read("models/order.py"));
  assert.ok(order.includes(`${HEAD}\n- order — One line of a sales order.\n`), order);
  assert.ok(!order.includes("customer —"), order);
  assert.deepEqual(box.seen(), [CUSTOMER_ID, "entity_type/order"]);
  assert.deepEqual(await box.start(FILE_HOOK, ["PreCompact"], {}, dir), SILENT);
  assert.deepEqual(box.seen(), []);
  const edit = await box.start(
    FILE_HOOK,
    ["PreToolUse"],
    { tool_name: "Edit", tool_input: { file_path: path.join(dir, "models/customer.py") } },
    dir,
  );
  assert.ok(context(edit).includes("- customer — A paying account.\n"));
});

test("a read of a file a term names looks the checkout up once for its memory and its terms", {
  skip: process.platform === "win32" && "the git wrapper is a shell script",
}, async (t) => {
  // A git that logs each call, then runs the real one.
  const wrap = fs.mkdtempSync(path.join(os.tmpdir(), "loom-vocabulary-git-"));
  t.after(() => fs.rmSync(wrap, { recursive: true, force: true }));
  const log = path.join(wrap, "calls");
  const realGit = execFileSync("sh", ["-c", "command -v git"], { encoding: "utf8" }).trim();
  fs.writeFileSync(path.join(wrap, "git"), `#!/bin/sh\nprintf '%s\\n' "$*" >> "${log}"\nexec "${realGit}" "$@"\n`, {
    mode: 0o755,
  });
  const box = await fixture(t, () => ({ total: 0, rendered: "" }), {
    PATH: `${wrap}${path.delimiter}${process.env.PATH}`,
  });
  const dir = path.join(box.tmp, "repo");
  fs.mkdirSync(dir);
  checkout(dir);
  const origin = repoIdentity("https://github.com/acme/billing.git").id;
  box.started({ vocabulary_manifest: { ...MANIFEST, paths: { [`${origin}:models/customer.py`]: [0] } } });
  const read = await box.start(
    FILE_HOOK,
    ["PostToolUse"],
    { tool_name: "Read", tool_input: { file_path: path.join(dir, "models/customer.py") } },
    dir,
  );
  assert.ok(context(read).includes("- customer — A paying account.\n"));
  assert.ok(
    box.requests.some((r) => r.url === "/v1/memory.for_file"),
    "the file's memory was asked too",
  );
  const calls = fs.readFileSync(log, "utf8").split("\n");
  const count = (args) => calls.filter((c) => c === args).length;
  assert.equal(count("rev-parse --show-toplevel"), 1);
  assert.equal(count("config --get-regexp ^remote\\..*\\.url$"), 1);
});

test("a compaction forgets the terms told with the file lookups off", async (t) => {
  const box = await fixture(t, () => ({}), { LOOM_FILE_CONTEXT: "off" });
  box.started({ vocabulary_manifest: MANIFEST });
  await box.prompt("why is the customer count off?");
  assert.deepEqual(box.seen(), [CUSTOMER_ID]);
  await box.start(FILE_HOOK, ["PreCompact"], {});
  assert.deepEqual(box.seen(), []);
});
