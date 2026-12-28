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
import { durablePath, writeDurable } from "../lib/durable-state.mjs";
import { cachePathFor } from "../lib/repo-scope.mjs";
import { likelyUsed, noteAgentCall, noteServed } from "../lib/likely-used.mjs";
import { repoIdentity } from "../lib/loom-client.mjs";
import { MEMORY_SECTIONS, RECALL_SECTIONS } from "../lib/prompt-recall.mjs";
import { writeRunBegun } from "../lib/run-hook.mjs";
import { changeCommit } from "../lib/session-memory.mjs";
import { noteCall, recallCounts } from "../lib/recall-gate.mjs";
import { newRecord } from "../lib/session-lineage.mjs";
import { readLog } from "../lib/session-log.mjs";
import { shown } from "../lib/shown-records.mjs";
import { readJsonFile, readSessionState, sessionStatePath } from "../lib/tmp-state.mjs";
import { writeVocabularyStub } from "../lib/vocabulary.mjs";
import { hostEnv, withTmpdir } from "./host-env.mjs";
import { lateLauncher } from "./late-launcher.mjs";

const HOOK = fileURLToPath(new URL("../hooks/loom-prompt-recall.mjs", import.meta.url));
const SUBAGENT_HOOK = fileURLToPath(new URL("../hooks/loom-subagent-recall.mjs", import.meta.url));
const PACK = {
  section_meta: { memories: { abstain: false, retrieval_confidence: 0.8 } },
  blocks: [
    { section: "memories", label: "recall.memories", rendered: "- use the unit suite", citations: ["memory:n/k"] },
  ],
};

async function fixture(t, response, mode = "first", switches = {}) {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "loom-recall-hook-"));
  const requests = [];
  const server = http.createServer((req, res) => {
    let body = "";
    req.on("data", (chunk) => (body += chunk));
    req.on("end", async () => {
      const parsed = JSON.parse(body);
      requests.push({ url: req.url, body: parsed, headers: req.headers });
      const answer = typeof response === "function" ? await response(req.url, parsed) : response;
      res.setHeader("content-type", "application/json");
      res.end(JSON.stringify(answer));
    });
  });
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  t.after(async () => {
    server.closeAllConnections();
    await new Promise((resolve) => server.close(resolve));
    fs.rmSync(tmp, { recursive: true, force: true });
  });
  const env = hostEnv({
    PATH: process.env.PATH,
    HOME: tmp,
    TMPDIR: tmp,
    LOOM_BASE_URL: `http://127.0.0.1:${server.address().port}`,
    LOOM_API_KEY: "test-token",
    LOOM_ORG: "o",
    LOOM_NAMESPACE: "n",
    ...(mode ? { LOOM_PROMPT_RECALL: mode } : {}),
    LOOM_HOOK_DEBUG: "on",
    ...switches,
  });
  /** Start `hook` for `event` with `payload` as the session's next call, as `client` runs it (none: Claude Code). */
  const start = (hook, event, payload, client = "") =>
    new Promise((resolve, reject) => {
      const child = spawn(process.execPath, [hook, event, ...(client ? [client] : [])], { cwd: tmp, env });
      let out = "";
      let err = "";
      child.on("error", reject);
      child.stdout.on("data", (chunk) => (out += chunk));
      child.stderr.on("data", (chunk) => (err += chunk));
      child.on("close", (code) => resolve({ code, out, err }));
      child.stdin.end(JSON.stringify({ cwd: tmp, session_id: "session", ...payload }));
    });
  const run = (prompt) => start(HOOK, "UserPromptSubmit", { prompt });
  return { requests, run, start, tmp, url: env.LOOM_BASE_URL };
}

/** The records the session's `agentId` was shown, from the state in `tmp`. */
const shownIn = (tmp, agentId) => withTmpdir(tmp, () => shown("session", agentId));
/** What the session's recall did, from the state in `tmp`. */
const countsIn = (tmp) => withTmpdir(tmp, () => recallCounts("session"));
/** Two unanswered calls of the session, noted in `tmp`: its recall is paused. */
const pauseIn = (tmp) =>
  withTmpdir(tmp, () => [1, 2].forEach(() => noteCall("session", { kind: "file", answered: false })));

for (const [name, response] of [
  ["an abstaining answer", { blocks: [], section_meta: { memories: { abstain: true } } }],
  [
    "a low-confidence answer",
    { ...PACK, section_meta: { memories: { citations: ["memory:n/k"], retrieval_confidence: 0.2 } } },
  ],
]) {
  test(`first-prompt recall spends one request after ${name}`, async (t) => {
    const { requests, run } = await fixture(t, response);
    for (const prompt of ["why did this test fail?", "which test should I run?"]) {
      assert.deepEqual(await run(prompt), { code: 0, out: "", err: "" });
    }
    assert.equal(requests.length, 1);
    assert.equal(requests[0].url, "/v1/context.pack");
  });
}

const CASE_KEY = "cases/OPS-42";
const CASE_PROMPT = "Investigate case OPS-42. Writes have stopped.";
const CASE_ROW = {
  user_id: "-",
  session_id: "-",
  found: true,
  memory_type: "episodic",
  tags: [],
  sensitivity: "",
  stage: "",
  status: "active",
  confidence: 1,
  agent: "reader",
  value: { topic: "OPS-42", lead: "Check the storage queue.", extra: "unrelated" },
};
const CASE_ENV = { LOOM_MODE: "memory", LOOM_CASE_KEY: CASE_KEY };

for (const client of ["claude-code", "codex"]) {
  test(client + " reads a case window without an offset as UTC", async (t) => {
    const at = (hours) => new Date(Date.now() + hours * 3600000).toISOString().slice(0, -1);
    const row = { ...CASE_ROW, valid_at: at(-1), valid_to: at(1), expires_at: at(1) };
    const { start } = await fixture(t, row, "", { ...CASE_ENV, TZ: "Asia/Kolkata" });
    const result = await start(HOOK, "UserPromptSubmit", { prompt: CASE_PROMPT }, client);
    assert.match(result.out, /Check the storage queue/);
  });

  test(client + " reads the configured case once, without sending the symptom", async (t) => {
    const { start, requests, tmp } = await fixture(t, CASE_ROW, "", CASE_ENV);
    const run = (prompt) => start(HOOK, "UserPromptSubmit", { prompt }, client);
    for (const prompt of [
      "Investigate why the writes stopped.",
      "Investigate OPS-420 instead.",
      "Compare OPS-42 and OPS-43.",
      "loom: no-recall\n" + CASE_PROMPT,
    ]) {
      assert.equal((await run(prompt)).out, "");
    }
    assert.equal(requests.length, 0);
    const first = await run(CASE_PROMPT);
    assert.deepEqual(
      requests.map((r) => r.url),
      ["/v1/memory.get"],
    );
    assert.equal(requests[0].body.memory_key, CASE_KEY);
    for (const name of ["user_id", "session_id", "sensitivity", "fact_scope", "stage", "memory_type", "tags"])
      assert.ok(requests[0].body.fields.includes(name), name);
    assert.equal(requests[0].body.namespace, "n");
    assert.doesNotMatch(JSON.stringify(requests), /Writes have stopped/);
    const context = JSON.parse(first.out).hookSpecificOutput.additionalContext;
    assert.match(context, /<loom-recalled-data id=/);
    assert.match(context, /^Loom recall for this prompt:/);
    assert.match(context, /OPS-42/);
    assert.match(context, /Check the storage queue/);
    assert.doesNotMatch(context, /unrelated/);
    assert.deepEqual(shownIn(tmp), ["memory:n/cases/OPS-42"]);
    // The file hook can still deliver the rest of a linked record.
    assert.deepEqual(
      withTmpdir(tmp, () => readSessionState("file-context", "session").held ?? {}),
      {},
    );
    assert.equal((await run(CASE_PROMPT)).out, "");
    assert.equal(requests.length, 1);
  });

  for (const mode of ["code", "both", "memory"]) {
    test(client + " keeps ordinary recall in " + mode + " without an active case", async (t) => {
      const { start, requests } = await fixture(t, PACK, "", {
        LOOM_MODE: mode,
        ...(mode !== "memory" ? { LOOM_CASE_KEY: CASE_KEY } : {}),
      });
      const { out } = await start(HOOK, "UserPromptSubmit", { prompt: CASE_PROMPT }, client);
      assert.deepEqual(
        requests.map((r) => r.url),
        mode === "code" ? [] : ["/v1/context.pack"],
      );
      if (mode === "code") assert.equal(out, "");
      else assert.match(out, /use the unit suite/);
    });
  }
}

test("case recall stops on a miss or an unusable answer, without a wider search", async (t) => {
  for (const change of [
    { found: false },
    { private: true },
    { sensitivity: "high" },
    { sensitivity: "low", value: { ...CASE_ROW.value, lead: "PIN is 4471" } },
    { sensitivity: "low", value: { ...CASE_ROW.value, lead: "123-45-6789" } },
    { sensitivity: "low", value: { ...CASE_ROW.value, lead: "4111 1111 1111 1111" } },
    { sensitivity: "low", tags: [" Sensitivity:HIGH "] },
    { tags: undefined },
    { sensitivity: undefined },
    { stage: "undecided" },
    { user_id: "another-user" },
    { session_id: "other-session" },
    { session_id: undefined },
    { fact_scope: "session" },
    { fact_scope: "branch" },
    { fact_scope: "person" },
    { memory_type: "reflection" },
    { status: "superseded" },
    { confidence: 0.1 },
    { expires_at: new Date(0).toISOString() },
    { value: { ...CASE_ROW.value, topic: "OPS-420" } },
    { value: { ...CASE_ROW.value, lead: "test-token" } },
    { value: { ...CASE_ROW.value, lead: "x".repeat(500) } },
  ]) {
    // memory.get projects the requested fields and always returns the private flag.
    const project = (_, { fields = [] }) =>
      Object.fromEntries(
        Object.entries({ ...CASE_ROW, ...change }).filter(([key]) => ["found", "private", ...fields].includes(key)),
      );
    const { run, requests } = await fixture(t, project, "", CASE_ENV);
    assert.deepEqual(await run(CASE_PROMPT), { code: 0, out: "", err: "" });
    assert.deepEqual(
      requests.map((r) => r.url),
      ["/v1/memory.get"],
    );
  }
});

test("case recall ignores another repository's lead", async (t) => {
  const { run, requests } = await fixture(t, { ...CASE_ROW, tags: ["repo:aaaaaaaaaa"] }, "", {
    ...CASE_ENV,
    LOOM_REPO_REMOTE: "https://git.example/acme/app.git",
  });
  assert.equal((await run(CASE_PROMPT)).out, "");
  assert.deepEqual(
    requests.map((r) => r.url),
    ["/v1/memory.get"],
  );
});

test("case recall needs a single successful claim before reading", async (t) => {
  const { run, requests } = await fixture(t, CASE_ROW, "on", CASE_ENV);
  const answers = await Promise.all([run(CASE_PROMPT), run(CASE_PROMPT)]);
  assert.equal(answers.filter((v) => v.out).length, 1);
  assert.equal(requests.length, 1);
  const missing = path.join(os.tmpdir(), "loom-no-state-" + process.pid, "absent");
  const unavailable = await fixture(t, CASE_ROW, "", { ...CASE_ENV, TMPDIR: missing });
  assert.equal((await unavailable.run(CASE_PROMPT)).out, "");
  assert.equal(unavailable.requests.length, 0);
});

test("case recall respects prompt switches, pauses and the session key format", async (t) => {
  for (const settings of [
    { LOOM_PROMPT_CONTEXT: "off" },
    { LOOM_PROMPT_RECALL: "off" },
    { LOOM_CASE_KEY: "../OPS-42" },
    {},
  ]) {
    const { run, requests, tmp } = await fixture(t, CASE_ROW, "", { ...CASE_ENV, ...settings });
    if (!Object.keys(settings).length) pauseIn(tmp);
    assert.equal((await run(CASE_PROMPT)).out, "");
    assert.equal(requests.length, 0);
  }
});

test("first-prompt recall emits an accepted answer once", async (t) => {
  const { requests, run } = await fixture(t, PACK);
  const first = await run("why did this test fail?");
  assert.equal(first.code, 0);
  assert.equal(first.err, "");
  assert.match(JSON.parse(first.out).hookSpecificOutput.additionalContext, /use the unit suite/);
  assert.deepEqual(await run("which test should I run?"), { code: 0, out: "", err: "" });
  assert.equal(requests.length, 1);
});

test("a recalled memory is printed with what is not drawn escaped", async (t) => {
  const rendered = "- use the unit suite \u202e\u{e0049} kept";
  const { run } = await fixture(t, { ...PACK, blocks: [{ ...PACK.blocks[0], rendered }] });
  const { code, out, err } = await run("why did this test fail?");
  assert.equal(code, 0, err);
  const text = JSON.parse(out).hookSpecificOutput.additionalContext;
  assert.ok(text.includes("- use the unit suite \\u202e\\udb40\\udc49 kept\n"), text);
  assert.doesNotMatch(text, /[\u202e\u{e0049}]/u);
});

test("the recall reads the namespaces the user took up and adds a team row where the home namespace abstains", async (t) => {
  const team = '- [memory:team/deploy-window by=ann date=2026-11-02] "Deploys freeze on Fridays."';
  const { requests, run } = await fixture(t, {
    section_meta: {
      memories: { abstain: true, citations: ["memory:n/k"] },
      taken_up_memories: { citations: ["memory:team/deploy-window"] },
    },
    blocks: [
      ...PACK.blocks,
      {
        section: "taken_up_memories",
        label: "recall.taken_up_memories",
        rendered: team,
        citations: ["memory:team/deploy-window"],
      },
    ],
  });
  const first = await run("why did this test fail?");
  assert.equal(first.err, "");
  assert.equal(requests[0].body.namespace_scope, "taken_up");
  assert.equal(requests[0].body.namespace, "n");
  const context = JSON.parse(first.out).hookSpecificOutput.additionalContext;
  assert.ok(context.includes(team));
  assert.doesNotMatch(context, /use the unit suite/, "the home memory the search abstained on is not shown");
});

test("a record of code before a commit in the checkout's history is not recalled", async (t) => {
  const response = {
    section_meta: { memories: { abstain: false, retrieval_confidence: 0.8, session_changes: {} } },
    blocks: [
      {
        section: "memories",
        label: "recall.memories",
        rendered: [
          "- [memory:n/cause changed_in=aaaa] `load` in src/a.py drops the last row.",
          "- [memory:n/fix changed_in=aaaa] `load` dropped a row. Fixed in `load` in src/a.py.",
          "- [memory:n/unknown changed_in=bbbb] `save` in src/b.py never flushes.",
          "- [memory:n/pair] `load` in src/a.py and `Row.parse` in src/row.py change together.",
        ].join("\n"),
        citations: ["memory:n/cause", "memory:n/fix", "memory:n/unknown", "memory:n/pair"],
      },
    ],
  };
  const { run, tmp } = await fixture(t, response);
  const git = (...args) =>
    execFileSync("git", ["-c", "user.email=t@t", "-c", "user.name=t", ...args], { cwd: tmp, encoding: "utf8" }).trim();
  git("init", "-q");
  const began = Date.now() - 60_000;
  fs.mkdirSync(path.join(tmp, "src"));
  fs.writeFileSync(path.join(tmp, "src/a.py"), "fixed\n");
  git("add", "src/a.py");
  git("commit", "-q", "-m", "the fix");
  // The commit as the SessionEnd capture of the fixing session names it.
  const fix = await changeCommit(tmp, began, [path.join(tmp, "src/a.py")]);
  assert.equal(fix, git("rev-parse", "HEAD"));
  git("commit", "-q", "--allow-empty", "-m", "later work");
  response.section_meta.memories.session_changes = {
    "memory:n/cause": { commit: fix, fixed: "" },
    "memory:n/fix": { commit: fix, fixed: "Fixed in `load` in src/a.py." },
    // A commit this clone does not have: nothing says the checkout holds it.
    "memory:n/unknown": { commit: "b".repeat(40), fixed: "" },
  };
  const { code, out, err } = await run("why does the loader drop rows?");
  assert.equal(code, 0, err);
  const text = JSON.parse(out).hookSpecificOutput.additionalContext;
  assert.doesNotMatch(text, /drops the last row|dropped a row/);
  assert.ok(
    text.includes(`- [memory:n/fix fixed_in=${fix.slice(0, 12)}, which this checkout holds] Fixed in \`load\``),
  );
  assert.match(text, /never flushes/);
  // What the same session wrote about the file that holds after its change is
  // not listed by the pack, and is delivered.
  assert.match(text, /change together/);
});

test("unqualified prompts leave the first recall available", async (t) => {
  const { requests, run } = await fixture(t, PACK);
  for (const prompt of [
    "yes",
    "/clickhouse-loom:loom-status",
    "Use only the supplied excerpt. What does it return?",
    "Review my uncommitted changes in parser.py.",
  ]) {
    assert.deepEqual(await run(prompt), { code: 0, out: "", err: "" });
  }
  assert.equal(requests.length, 0);
  const first = await run("why did this test fail?");
  assert.equal(first.code, 0);
  assert.match(first.out, /use the unit suite/);
  assert.equal(requests.length, 1);
});

for (const mode of ["first", "topic", "on"]) {
  test(`${mode} recall sends nothing for a host's notice that a background task ended`, async (t) => {
    const { requests, run, tmp } = await fixture(t, PACK, mode);
    const notice = (command) =>
      `<task-notification>\n<task-id>b7</task-id>\n<status>completed</status>\n` +
      `<summary>Background command "${command}" completed (exit code 0)</summary>\n</task-notification>`;
    // The second names a word the hook reads as a request for saved memory.
    for (const command of ["Run the parser checks", "Rebuild the lessons index"])
      assert.deepEqual(await run(notice(command)), { code: 0, out: "", err: "" });
    assert.equal(requests.length, 0);
    assert.match((await run("why did this test fail?")).out, /use the unit suite/);
    assert.equal(requests.length, 1);
    // Only `topic` keeps a state, and a notice adds no term and no prompt to it.
    const state = topicState(tmp);
    assert.equal(state?.prompts, mode === "topic" ? 1 : undefined);
    await run(notice("Rebuild the lessons index"));
    assert.deepEqual(topicState(tmp), state);
  });
}

test("recall on attempts each qualifying prompt after an empty answer", async (t) => {
  const { requests, run } = await fixture(t, { blocks: [] }, "on");
  for (const prompt of ["why did this test fail?", "which test should I run?"]) {
    assert.deepEqual(await run(prompt), { code: 0, out: "", err: "" });
  }
  assert.equal(requests.length, 2);
});

for (const prompt of [
  "Where is Parser.parse_record defined, and what arguments does it take?",
  "Which callers of Parser.parse_record can you establish from this checkout?",
  "What code could be affected if I change how Parser.parse_record validates names?",
]) {
  test(`default recall skips a named code-only question: ${prompt}`, async (t) => {
    const response = { blocks: [] };
    const { requests, run } = await fixture(t, response);
    assert.deepEqual(await run(prompt), { code: 0, out: "", err: "" });
    assert.equal(requests.length, 0);
    Object.assign(response, PACK);
    assert.match((await run("What did we decide about record prefixes?")).out, /use the unit suite/);
    assert.equal(requests.length, 1, "skipping code leaves the first recall attempt available");
  });
}

for (const memory of [
  "Include our saved decision.",
  "Include our memory.",
  "Include our conventions.",
  "Include our lessons.",
  "Recall our rationale.",
  "What did we decide about record prefixes?",
]) {
  test(`default recall keeps a mixed code question with ${memory}`, async (t) => {
    const { requests, run } = await fixture(t, PACK);
    const result = await run(`Where is Parser.parse_record defined? ${memory}`);
    assert.equal(result.code, 0);
    assert.match(result.out, /use the unit suite/);
    assert.equal(requests.length, 1);
  });
}

test("explicit on still recalls for each named code question", async (t) => {
  const { requests, run } = await fixture(t, { blocks: [] }, "on");
  for (const prompt of ["Where is Parser.parse_record defined?", "Who calls Parser.parse_record?"])
    assert.deepEqual(await run(prompt), { code: 0, out: "", err: "" });
  assert.equal(requests.length, 2);
});

for (const mode of ["first", "on"]) {
  for (const prompt of [
    "Review my uncommitted changes in parser.py. Cite the saved decision about validation.",
    "Find the exact error string invalid record locally. What did we decide about that error?",
  ]) {
    test(`${mode} recall keeps an explicit memory request alongside local code: ${prompt}`, async (t) => {
      const { requests, run } = await fixture(t, PACK, mode);
      const result = await run(prompt);
      assert.match(result.out, /use the unit suite/);
      assert.equal(requests.length, 1);
    });
  }
  test(`${mode} recall respects supplied-only evidence even when it mentions decisions`, async (t) => {
    const { requests, run } = await fixture(t, PACK, mode);
    assert.deepEqual(await run("Use only the supplied excerpt. It describes our saved decision."), {
      code: 0,
      out: "",
      err: "",
    });
    assert.equal(requests.length, 0);
  });
}

const SILENT = { code: 0, out: "", err: "" };
const QUESTIONS = ["why did this test fail?", "which test should I run?"];

test("with no variable and no option the recall is the first qualifying prompt's", async (t) => {
  const { requests, run } = await fixture(t, PACK, null);
  assert.match((await run(QUESTIONS[0])).out, /use the unit suite/);
  assert.deepEqual(await run(QUESTIONS[1]), SILENT);
  assert.equal(requests.length, 1);
});

test("the prompt_recall option picks the mode, and the variable outranks it", async (t) => {
  const every = await fixture(t, { blocks: [] }, null, { CLAUDE_PLUGIN_OPTION_PROMPT_RECALL: "on" });
  for (const prompt of QUESTIONS) assert.deepEqual(await every.run(prompt), SILENT);
  assert.equal(every.requests.length, 2);
  const never = await fixture(t, PACK, null, { CLAUDE_PLUGIN_OPTION_PROMPT_RECALL: "off" });
  for (const prompt of QUESTIONS) assert.deepEqual(await never.run(prompt), SILENT);
  assert.equal(never.requests.length, 0);
  const variable = await fixture(t, PACK, "first", { CLAUDE_PLUGIN_OPTION_PROMPT_RECALL: "off" });
  assert.match((await variable.run(QUESTIONS[0])).out, /use the unit suite/);
  assert.equal(variable.requests.length, 1);
});

test("the prompt_recall option reads the on-words of the other switches as on, and any other value as off", async (t) => {
  for (const word of ["true", "yes", "1"]) {
    const every = await fixture(t, { blocks: [] }, null, { CLAUDE_PLUGIN_OPTION_PROMPT_RECALL: word });
    for (const prompt of QUESTIONS) assert.deepEqual(await every.run(prompt), SILENT);
    assert.equal(every.requests.length, 2, word);
  }
  const unknown = await fixture(t, PACK, null, { CLAUDE_PLUGIN_OPTION_PROMPT_RECALL: "always" });
  for (const prompt of QUESTIONS) assert.deepEqual(await unknown.run(prompt), SILENT);
  assert.equal(unknown.requests.length, 0);
});

for (const [name, mode, switches] of [
  ["the option, in the default mode", null, { CLAUDE_PLUGIN_OPTION_PROMPT_CONTEXT: "false" }],
  ["the variable, over recall on every prompt", "on", { LOOM_PROMPT_CONTEXT: "off" }],
  [
    "the option, over the prompt_recall option",
    null,
    { CLAUDE_PLUGIN_OPTION_PROMPT_CONTEXT: "false", CLAUDE_PLUGIN_OPTION_PROMPT_RECALL: "on" },
  ],
  [
    "the option, in a hand-wired memory install",
    "first",
    { CLAUDE_PLUGIN_OPTION_PROMPT_CONTEXT: "false", LOOM_MODE: "memory" },
  ],
]) {
  test(`prompt_context off sends no recall and adds nothing: ${name}`, async (t) => {
    const { requests, run } = await fixture(t, PACK, mode, switches);
    for (const prompt of [...QUESTIONS, "What did we decide about record prefixes?"]) {
      assert.deepEqual(await run(prompt), SILENT);
    }
    assert.equal(requests.length, 0);
  });
}

test("LOOM_PROMPT_CONTEXT on outranks the option that turned the prompt's context off", async (t) => {
  const switches = { LOOM_PROMPT_CONTEXT: "on", CLAUDE_PLUGIN_OPTION_PROMPT_CONTEXT: "false" };
  const { requests, run } = await fixture(t, PACK, null, switches);
  assert.match((await run(QUESTIONS[0])).out, /use the unit suite/);
  assert.equal(requests.length, 1);
});

for (const [name, switches, deadline] of [
  ["the default bound", {}, 3000],
  ["LOOM_HOOK_TIMEOUT_MS", { LOOM_HOOK_TIMEOUT_MS: "4200" }, 4200],
  ["a bound past the field's ceiling", { LOOM_HOOK_TIMEOUT_MS: "90000" }, 60000],
]) {
  test(`the recall sends its request bound as the pack's deadline: ${name}`, async (t) => {
    const { requests, run } = await fixture(t, PACK, "first", switches);
    assert.match((await run(QUESTIONS[0])).out, /use the unit suite/);
    assert.equal(requests[0].body.deadline_ms, deadline);
  });
}

test("a pack cut at the deadline adds the sections that finished", async (t) => {
  const cut = { ...PACK, partial: true, partial_reason: "deadline 3000 ms: procedures not finished" };
  const { run } = await fixture(t, cut);
  const first = await run(QUESTIONS[0]);
  assert.equal(first.err, "");
  assert.match(JSON.parse(first.out).hookSpecificOutput.additionalContext, /use the unit suite/);
});

const FILE_HOOK = fileURLToPath(new URL("../hooks/loom-file-context.mjs", import.meta.url));
// A record longer than the line that stands for it, as a session capture writes one
// and the pack carries it: its key, then its stored text as a JSON string.
const FIX =
  '- [memory:n/k] "`load_rows` dropped the last row of a file with no final ' +
  'newline. Fixed in src/loader.py. Tests: pytest tests/test_loader.py::test_last_row."';
const POINTER =
  "- [memory:n/k] is about src/loader.py and is not shown: read it by this key if the task touches that file.";
/** A pack whose one record is linked to load_rows in src/loader.py of the
 *  repository indexed under `codeNamespace`. */
const linkedPack = (codeNamespace = "code-app") => ({
  section_meta: {
    memories: {
      abstain: false,
      retrieval_confidence: 0.8,
      code_places: {
        "memory:n/k": [{ path: "src/loader.py", name: "pkg.loader::load_rows", code_namespace: codeNamespace }],
      },
    },
  },
  blocks: [{ section: "memories", label: "recall.memories", rendered: FIX, citations: ["memory:n/k"] }],
});
// What memory.for_file renders for the record, and the row it names as printed
// (server/memory/app/for_file.py).
const ROW = "- k: `load_rows` dropped the last row";
const FOR_FILE = {
  total: 1,
  rendered: `Loom: 1 memory anchored to src/loader.py — read before editing:\n${ROW}`,
  printed: [{ namespace: "n", memory_key: "k", line: ROW }],
};

/** A fixture whose session runs in a git checkout that holds src/loader.py:
 *  a clone of `remote` when it names one, of the repository this Loom indexes
 *  with `code-app` as its primary namespace when `indexed`. `answer(url)` is what the
 *  server says; by default the linked record, at a prompt and for its file. */
async function checkoutFixture(
  t,
  {
    switches = {},
    remote = "https://git.example/acme/app.git",
    indexed = true,
    answer = (url) => (url === "/v1/memory.for_file" ? FOR_FILE : linkedPack()),
  } = {},
) {
  const made = await fixture(t, answer, "first", switches);
  execFileSync("git", ["init", "-q"], { cwd: made.tmp });
  if (remote) execFileSync("git", ["remote", "add", "origin", remote], { cwd: made.tmp });
  fs.mkdirSync(path.join(made.tmp, "src"));
  fs.writeFileSync(path.join(made.tmp, "src/loader.py"), "def load_rows(): ...\n");
  // The entry the session's repository lookup left for this server and token.
  const entry = { ts: Date.now(), indexed, org: "o", namespace: "code-app-1", primaryNamespace: "code-app" };
  fs.writeFileSync(
    cachePathFor(made.tmp, made.tmp, { serverUrl: made.url, token: "test-token" }),
    JSON.stringify(entry),
  );
  return made;
}

const recalled = ({ out, err }) => {
  assert.equal(err, "");
  return JSON.parse(out).hookSpecificOutput.additionalContext;
};

test("a record linked to a file of the checkout is one line at the prompt, and a read of the file adds it", async (t) => {
  const { requests, run, start, tmp } = await checkoutFixture(t);
  const context = recalled(await run(QUESTIONS[0]));
  assert.ok(context.includes(`\n${POINTER}\n</loom-recalled-data`), context);
  assert.doesNotMatch(context, /dropped the last row/);
  // The key is in the session.
  assert.deepEqual(shownIn(tmp), ["memory:n/k"]);
  // The read of that file asks memory.for_file in the scope the pack listed the place for: the session's
  // namespace and the place's code namespace.
  const read = { tool_name: "Read", tool_input: { file_path: path.join(tmp, "src/loader.py") } };
  const added = await start(FILE_HOOK, "PostToolUse", { ...read, tool_response: { type: "text" } });
  assert.equal(added.err, "");
  assert.match(JSON.parse(added.out).hookSpecificOutput.additionalContext, /- k: `load_rows` dropped the last row/);
  const [pack, forFile] = requests;
  assert.equal(requests.length, 2);
  assert.equal(pack.url, "/v1/context.pack");
  assert.equal(forFile.url, "/v1/memory.for_file");
  const { namespace, path: asked, extra_namespaces: extra, tags } = forFile.body;
  assert.deepEqual(
    { namespace, asked, extra },
    { namespace: pack.body.namespace, asked: "src/loader.py", extra: ["code-app"] },
  );
  assert.match(tags[0], /^repo:[0-9a-f]{10}$/);
});

test("the prompt recall and the file lookup name the session's repository and the hook's client", async (t) => {
  const repo = `repo:${repoIdentity("https://git.example/acme/app.git").id}`;
  const named = (r) => [r.url, r.headers["x-loom-repo"], r.headers["x-loom-client"]];
  for (const client of ["claude-code", "codex"]) {
    const { requests, start, tmp } = await checkoutFixture(t);
    const asClient = client === "codex" ? "codex" : "";
    await start(HOOK, "UserPromptSubmit", { prompt: QUESTIONS[0] }, asClient);
    const read = { tool_name: "Read", tool_input: { file_path: path.join(tmp, "src/loader.py") } };
    await start(FILE_HOOK, "PostToolUse", { ...read, tool_response: { type: "text" } }, asClient);
    assert.deepEqual(requests.map(named), [
      ["/v1/context.pack", repo, client],
      ["/v1/memory.for_file", repo, client],
    ]);
  }
  // A folder outside a checkout names no repository, and still the client.
  const switches = { GIT_CEILING_DIRECTORIES: os.tmpdir() };
  const { requests, run } = await fixture(t, PACK, "first", switches);
  await run(QUESTIONS[0]);
  assert.deepEqual(requests.map(named), [["/v1/context.pack", undefined, "claude-code"]]);
});

test("a record recalled whole at the prompt is not added again at a read of its file", async (t) => {
  const { requests, run, start, tmp } = await checkoutFixture(t);
  // The prompt names the record's file, so it gets the record itself.
  assert.match(recalled(await run("why does loader.py drop a row?")), /dropped the last row of a file/);
  const read = { tool_name: "Read", tool_input: { file_path: path.join(tmp, "src/loader.py") } };
  const added = await start(FILE_HOOK, "PostToolUse", { ...read, tool_response: { type: "text" } });
  assert.deepEqual(added, { code: 0, out: "", err: "" });
  assert.deepEqual(
    requests.map((r) => r.url),
    ["/v1/context.pack", "/v1/memory.for_file"],
    "the file is asked about",
  );
  // A subagent was not given the prompt's record: its read of the file adds it.
  const sub = await start(FILE_HOOK, "PostToolUse", { ...read, agent_id: "agent-7", tool_response: { type: "text" } });
  assert.match(JSON.parse(sub.out).hookSpecificOutput.additionalContext, /- k: `load_rows` dropped the last row/);
});

for (const [name, prompt, switches] of [
  ["a prompt that names its file", "why does loader.py drop a row?", {}],
  ["a prompt that names its file in another letter case", "Loader.py drops a row", {}],
  ["a prompt that names its definition", "why does load_rows drop a row?", {}],
  ["a prompt that asks memory", "what did we decide about the row loader?", {}],
  ["the file hook off", QUESTIONS[0], { LOOM_FILE_CONTEXT: "off" }],
]) {
  test(`a record linked to a file of the checkout is recalled whole at the prompt: ${name}`, async (t) => {
    const { run } = await checkoutFixture(t, { switches });
    assert.match(recalled(await run(prompt)), /dropped the last row of a file with no final newline/);
  });
}

test("where no read of the file reaches the record, it is recalled whole at the prompt", async (t) => {
  const whole = /dropped the last row of a file with no final newline/;
  const outside = await fixture(t, linkedPack());
  fs.mkdirSync(path.join(outside.tmp, "src"));
  fs.writeFileSync(path.join(outside.tmp, "src/loader.py"), "def load_rows(): ...\n");
  assert.match(recalled(await outside.run(QUESTIONS[0])), whole);
  // A checkout with no remote names no repository: the file hook's lookup follows no link.
  const unnamed = await checkoutFixture(t, { remote: "" });
  assert.match(recalled(await unnamed.run(QUESTIONS[0])), whole);
  const without = await checkoutFixture(t);
  fs.rmSync(path.join(without.tmp, "src/loader.py"));
  assert.match(recalled(await without.run(QUESTIONS[0])), whole);
  // A checkout this Loom does not index, and one no lookup has answered for: the read follows no link.
  const unindexed = await checkoutFixture(t, { indexed: false });
  assert.match(recalled(await unindexed.run(QUESTIONS[0])), whole);
  const unasked = await checkoutFixture(t);
  fs.rmSync(cachePathFor(unasked.tmp, unasked.tmp, { serverUrl: unasked.url, token: "test-token" }));
  assert.match(recalled(await unasked.run(QUESTIONS[0])), whole);
});

test("a record of another repository that has a file at the same path is recalled whole", async (t) => {
  const made = await checkoutFixture(t);
  const other = await fixture(t, linkedPack("code-other"));
  // The same checkout and repository entry, asked of a server whose record is linked into another code namespace.
  for (const name of [".git", "src"])
    fs.cpSync(path.join(made.tmp, name), path.join(other.tmp, name), { recursive: true });
  const entry = { ts: Date.now(), indexed: true, org: "o", namespace: "code-app-1", primaryNamespace: "code-app" };
  fs.writeFileSync(
    cachePathFor(other.tmp, other.tmp, { serverUrl: other.url, token: "test-token" }),
    JSON.stringify(entry),
  );
  assert.match(recalled(await other.run(QUESTIONS[0])), /dropped the last row of a file with no final newline/);
});

test("the recall asks the pack to leave out the repository's rows that the session has in the plugin's own lines", async (t) => {
  const origin = "https://git.example/acme/app.git";
  const repo = repoIdentity(origin).id;
  const cost = `repo:${repo}/test-cost/pytest`;
  // The session is told the command conventions and the command cost on a POSIX host only (`conventionsOn`).
  const flags =
    process.platform === "win32" ? [] : [`repo:${repo}/command-flags/shell`, `repo:${repo}/command-cost/shell`];
  /** The keys a first prompt of a session in a checkout of the repository asks the pack to leave out. */
  const excluded = async (prompt, { client = "", report = false, switches = {}, payload = {} } = {}) => {
    const { requests, start, tmp } = await fixture(t, PACK, "first", { LOOM_REPO_REMOTE: origin, ...switches });
    execFileSync("git", ["init", "-q"], { cwd: tmp });
    if (report) {
      const state = sessionStatePath("test-report", "session", { tmp });
      fs.writeFileSync(state, JSON.stringify({ mtimeMs: 1, size: 1 }), { mode: 0o600 });
    }
    await start(HOOK, "UserPromptSubmit", { prompt, ...payload }, client);
    assert.deepEqual([requests[0].body.top_k, requests[0].body.token_budget], [3, 600]);
    return requests[0].body.exclude_keys ?? null;
  };
  const bug = "the loader raises an error on a file with no final newline";
  // A bug report of a Claude Code session: the command conventions row, and the test cost row where it has the report.
  assert.deepEqual(await excluded(bug, { report: true }), [cost, ...flags]);
  assert.deepEqual(await excluded(bug), flags.length ? flags : null);
  // No line of the rows hook: another client, a prompt that is no bug report, the test report off, no session id.
  assert.equal(await excluded(bug, { client: "codex", report: true }), null);
  assert.equal(await excluded("which test should I run?", { report: true }), null);
  assert.equal(await excluded(bug, { report: true, switches: { LOOM_TEST_REPORT: "off" } }), null);
  assert.equal(await excluded(bug, { payload: { session_id: "" } }), null);
});

test("a checkout whose repository has no id asks the pack to leave nothing out", async (t) => {
  const { requests, run, tmp } = await fixture(t, PACK);
  execFileSync("git", ["init", "-q"], { cwd: tmp });
  await run("the loader raises an error on a file with no final newline");
  assert.equal("exclude_keys" in requests[0].body, false);
});

test("a folder outside a checkout asks the pack to leave nothing out, with a remote named too", async (t) => {
  // git looks for no checkout above the folder, wherever the host keeps its temporary files.
  const switches = { LOOM_REPO_REMOTE: "https://git.example/acme/app.git", GIT_CEILING_DIRECTORIES: os.tmpdir() };
  const { requests, run, tmp } = await fixture(t, PACK, "first", switches);
  // The session has the test report, so the test cost key is held back on every host.
  const state = sessionStatePath("test-report", "session", { tmp });
  fs.writeFileSync(state, JSON.stringify({ mtimeMs: 1, size: 1 }), { mode: 0o600 });
  await run("the loader raises an error on a file with no final newline");
  assert.equal("exclude_keys" in requests[0].body, false);
});

// A past-session turn the pack found for a prompt's words, under its section's header.
const TURN = "- [session:old#3 2026-10-01 said=assistant] We dropped Redis: its hit rate was under 5 percent.";
const TURNS_BLOCK = {
  section: "conversations",
  label: "episodic.conversations",
  rendered: `Past-session turns (quotes, not current facts).\n${TURN}`,
  citations: ["session:old#3"],
};
/** The pack as the server answers: the sections asked for, the turns among them when asked. */
const packFor = (_url, body) => {
  const turns = body.only_sections.includes("conversations");
  const memory = body.only_sections.includes("memories");
  return {
    section_meta: {
      ...(memory ? PACK.section_meta : {}),
      ...(turns ? { conversations: { lexical_hits: 1, citations: TURNS_BLOCK.citations } } : {}),
    },
    blocks: [...(memory ? PACK.blocks : []), ...(turns ? [TURNS_BLOCK] : [])],
  };
};
const recallText = (out) => JSON.parse(out).hookSpecificOutput.additionalContext;

for (const mode of ["first", "on"]) {
  test(`${mode}: a first prompt without a history cue asks for no past-session turns`, async (t) => {
    const { requests, run } = await fixture(t, packFor, mode);
    const out = (await run("why does this test fail on CI?")).out;
    assert.deepEqual(requests[0].body.only_sections, MEMORY_SECTIONS);
    assert.equal("include_conversations" in requests[0].body, false);
    assert.equal("history_cue" in requests[0].body, false);
    assert.equal(recallText(out).includes("Past-session turns"), false);
  });

  test(`${mode}: "why did we drop Redis" as the first prompt injects matching turns after the memories`, async (t) => {
    const { requests, run } = await fixture(t, packFor, mode);
    const out = (await run("why did we drop Redis")).out;
    const body = requests[0].body;
    assert.deepEqual(body.only_sections, RECALL_SECTIONS);
    assert.equal(body.include_conversations, true);
    assert.equal(body.history_cue, true);
    assert.equal(body.query, "drop Redis", "the cue phrase is no search term");
    const text = recallText(out);
    assert.ok(text.length <= 1600, String(text.length));
    assert.ok(text.indexOf("use the unit suite") < text.indexOf(TURN), "the memories come first");
  });
}

test('first: "why did we drop Redis" as the third prompt asks for the turns alone and injects them', async (t) => {
  const { requests, run } = await fixture(t, packFor, "first");
  assert.match((await run("which test should I run for the parser?")).out, /use the unit suite/);
  assert.deepEqual(await run("how do I run it in watch mode, then?"), SILENT);
  const text = recallText((await run("why did we drop Redis")).out);
  assert.equal(requests.length, 2);
  assert.deepEqual(requests[1].body.only_sections, ["conversations"]);
  assert.equal(requests[1].body.history_cue, true);
  assert.equal(requests[1].body.query, "drop Redis");
  assert.ok(text.includes(TURN) && text.length <= 1600, text);
  assert.equal(text.includes("use the unit suite"), false);
});

test('on: "why did we drop Redis" as the third prompt asks for memories and turns', async (t) => {
  const { requests, run } = await fixture(t, packFor, "on");
  await run("which test should I run for the parser?");
  await run("how do I run the parser tests in watch mode?");
  const text = recallText((await run("why did we drop Redis")).out);
  assert.deepEqual(
    requests.map((r) => r.body.only_sections),
    [MEMORY_SECTIONS, MEMORY_SECTIONS, RECALL_SECTIONS],
  );
  assert.ok(text.includes(TURN) && text.length <= 1600, text);
});

test("past-session turns are asked on at most three prompts a session", async (t) => {
  const cues = [
    "why did we drop Redis",
    "have we tried pnpm for the workspace",
    "what did we decide about the retry budget?",
    "last time the deploy failed, what broke?",
  ];
  const every = await fixture(t, packFor, "on");
  for (const prompt of cues) await every.run(prompt);
  assert.deepEqual(
    every.requests.map((r) => r.body.only_sections),
    [RECALL_SECTIONS, RECALL_SECTIONS, RECALL_SECTIONS, MEMORY_SECTIONS],
  );
  // A history pass searches the prompt without its cue phrases; a cue past the third
  // is an ordinary prompt and sends it whole.
  assert.deepEqual(
    every.requests.map((r) => r.body.query),
    ["drop Redis", "pnpm for the workspace", "the retry budget?", "last time the deploy failed, what broke?"],
  );
  assert.equal("history_cue" in every.requests[3].body, false);
  // `first`: the first prompt's memories and turns, then turns alone, then nothing.
  const first = await fixture(t, packFor, "first");
  for (const prompt of cues) await first.run(prompt);
  assert.deepEqual(
    first.requests.map((r) => r.body.only_sections),
    [RECALL_SECTIONS, ["conversations"], ["conversations"]],
  );
});

test("a prompt of cue phrases alone asks for no past-session turns and spends no pass", async (t) => {
  const first = await fixture(t, packFor, "first");
  await first.run("which test should I run for the parser?");
  assert.deepEqual(await first.run("why did we, last time?"), SILENT);
  assert.equal(first.requests.length, 1);
  // `on`: an ordinary recall for the whole prompt, and three passes are still left.
  const on = await fixture(t, packFor, "on");
  const cues = [
    "why did we drop Redis",
    "have we tried pnpm for the workspace",
    "what did we decide about the retry budget?",
  ];
  for (const prompt of ["why did we, last time?", ...cues]) await on.run(prompt);
  assert.deepEqual(
    on.requests.map((r) => r.body.only_sections),
    [MEMORY_SECTIONS, RECALL_SECTIONS, RECALL_SECTIONS, RECALL_SECTIONS],
  );
  assert.equal(on.requests[0].body.query, "why did we, last time?");
});

test("`first` and `topic` keep a first-prompt marker, `on` none", async (t) => {
  const marked = async (mode) => {
    const { run, tmp } = await fixture(t, packFor, mode);
    await run("which test should I run for the parser?");
    return fs.readdirSync(tmp).some((name) => name.startsWith("loom-prompt-recall-first-"));
  };
  assert.equal(await marked("first"), true);
  assert.equal(await marked("topic"), true);
  assert.equal(await marked("on"), false);
});

test("off asks for nothing, history cue or not", async (t) => {
  const { requests, run } = await fixture(t, packFor, "off");
  assert.deepEqual(await run("why did we drop Redis"), SILENT);
  assert.equal(requests.length, 0);
});

/** A parent session's transcript in `dir` of these lines. */
function parentTranscript(dir, lines) {
  const file = path.join(dir, "parent.jsonl");
  fs.writeFileSync(file, lines.map((line) => `${JSON.stringify(line)}\n`).join(""));
  return file;
}
const agentCall = (id, prompt, type) => ({
  type: "assistant",
  message: {
    content: [{ type: "tool_use", id, name: "Agent", input: { prompt, ...(type && { subagent_type: type }) } }],
  },
});
const agentResult = (id) => ({
  type: "user",
  message: { content: [{ type: "tool_result", tool_use_id: id, content: "done" }] },
});

test("a subagent starts with the recall of its pending task, every start, and leaves the prompt's own", async (t) => {
  const { requests, run, start, tmp } = await fixture(t, PACK);
  const transcript_path = parentTranscript(tmp, [agentCall("t1", "Find where the canary phrase is kept")]);
  for (const agent_id of ["a1", "a2"]) {
    const { code, out, err } = await start(SUBAGENT_HOOK, "SubagentStart", {
      transcript_path,
      agent_type: "general-purpose",
      agent_id,
    });
    assert.equal(code, 0, err);
    assert.equal(err, "");
    const answer = JSON.parse(out).hookSpecificOutput;
    assert.equal(answer.hookEventName, "SubagentStart");
    assert.match(answer.additionalContext, /use the unit suite/);
  }
  assert.deepEqual(
    requests.map((r) => [r.url, r.body.query, r.body.session_id]),
    Array(2).fill(["/v1/context.pack", "Find where the canary phrase is kept", "session"]),
  );
  // The session's first-prompt recall is still to come.
  assert.match(
    JSON.parse((await run("why did this test fail?")).out).hookSpecificOutput.additionalContext,
    /unit suite/,
  );
});

test("under LOOM_PROMPT_RECALL_FORMAT=pointers a prompt and a subagent get one line for each record, and a read of its file adds it", async (t) => {
  const { run, start, tmp } = await checkoutFixture(t, { switches: { LOOM_PROMPT_RECALL_FORMAT: "pointers" } });
  const line = "- [memory:n/k by=you] `load_rows` dropped the last row of a file with no final newline.";
  const read = "Read one in full with loom_memory_get (namespace and key are in the brackets).";
  const isPointer = (context) => {
    assert.ok(context.includes(`\n${line}\n</loom-recalled-data`), context);
    assert.ok(context.endsWith(`>\n${read}`), context);
  };
  // The prompt names the file: a whole recall would hold the record for the read of it.
  isPointer(recalled(await run("why does loader.py drop a row?")));
  const transcript_path = parentTranscript(tmp, [agentCall("t1", QUESTIONS[0])]);
  const started = { transcript_path, agent_type: "general-purpose", agent_id: "agent-7" };
  isPointer(recalled(await start(SUBAGENT_HOOK, "SubagentStart", started)));
  assert.deepEqual([shownIn(tmp), shownIn(tmp, "agent-7")], [["memory:n/k"], ["memory:n/k"]]);
  const fileRead = {
    tool_name: "Read",
    tool_input: { file_path: path.join(tmp, "src/loader.py") },
    tool_response: { type: "text" },
  };
  for (const agent of [{}, { agent_id: "agent-7" }]) {
    assert.match(
      recalled(await start(FILE_HOOK, "PostToolUse", { ...fileRead, ...agent })),
      /- k: `load_rows` dropped/,
    );
  }
});

test("a subagent asks for nothing with no pending call of its type, off the record, under no-recall or with recall off", async (t) => {
  const lines = [
    agentCall("t1", "Review the diff", "loom-reviewer"),
    agentCall("t2", "Explore the parser"),
    agentResult("t2"),
  ];
  const on = await fixture(t, PACK);
  const transcript_path = parentTranscript(on.tmp, lines);
  const ask = (box, payload = {}) =>
    box.start(SUBAGENT_HOOK, "SubagentStart", { transcript_path, agent_type: "loom-reviewer", ...payload });
  assert.deepEqual(await ask(on, { agent_type: "general-purpose" }), SILENT);
  assert.deepEqual(await ask(on, { transcript_path: path.join(on.tmp, "none") }), SILENT);
  assert.equal(on.requests.length, 0);
  assert.match(JSON.parse((await ask(on)).out).hookSpecificOutput.additionalContext, /use the unit suite/);
  // The session record a `loom: off-record` or a `loom: no-recall` prompt wrote.
  for (const state of [
    { off: true, ever_off: true, spans: [[1, null]] },
    { no_recall: { turn: "prompt-1", at_ms: 1 } },
  ]) {
    writeDurable(durablePath("sessions", "session", { env: { HOME: on.tmp } }), {
      ...newRecord({ session_id: "session" }, 1, "claude-code"),
      ...state,
    });
    assert.deepEqual(await ask(on), SILENT, JSON.stringify(state));
  }
  assert.equal(on.requests.length, 1);
  for (const switches of [{ LOOM_PROMPT_RECALL: "off" }, { LOOM_PROMPT_CONTEXT: "off" }]) {
    const box = await fixture(t, PACK, "first", switches);
    assert.deepEqual(await ask(box), SILENT, JSON.stringify(switches));
    assert.equal(box.requests.length, 0);
  }
});

test("a memory-free subagent sends nothing", async (t) => {
  const lines = [agentCall("t1", "Review the diff", "code-reviewer"), agentCall("t2", "Fix the parser", "worker")];
  const switches = { CLAUDE_PLUGIN_OPTION_NO_RECALL_AGENTS: "code-reviewer, verifier" };
  // With the recall off the task still goes out to match the session's team vocabulary.
  for (const [mode, op] of [
    ["first", "/v1/context.pack"],
    ["off", "/v1/namespace.try_ontology"],
  ]) {
    const { requests, start, tmp } = await fixture(t, PACK, mode, switches);
    withTmpdir(tmp, () => writeVocabularyStub("session"));
    const transcript_path = parentTranscript(tmp, lines);
    const started = (agent_type) =>
      start(SUBAGENT_HOOK, "SubagentStart", { transcript_path, agent_type, agent_id: agent_type });
    assert.deepEqual(await started("code-reviewer"), SILENT, mode);
    assert.deepEqual(requests, [], mode);
    await started("worker");
    assert.deepEqual(
      requests.map((r) => r.url),
      [op],
    );
  }
});

test("decisions an abstaining search printed alone reach neither the prompt nor a subagent", async (t) => {
  const cite = "decision:n/store";
  const decided = "- [n/store] pick a store → decided: ClickHouse";
  const { requests, run, start, tmp } = await fixture(t, {
    section_meta: { decisions: { citations: [cite], abstain: true, retrieval_confidence: 0.1 } },
    blocks: [{ section: "decisions", label: "governance.decisions", rendered: decided, citations: [cite] }],
  });
  assert.deepEqual(await run("why did this test fail?"), SILENT);
  const transcript_path = parentTranscript(tmp, [agentCall("t1", "Find where the canary phrase is kept")]);
  const started = { transcript_path, agent_type: "general-purpose", agent_id: "a1" };
  assert.deepEqual(await start(SUBAGENT_HOOK, "SubagentStart", started), SILENT);
  assert.equal(requests.length, 2);
});

test("a record a subagent got whole is not added again at its read of the file; the main thread's read adds it", async (t) => {
  const { start, tmp } = await checkoutFixture(t);
  const transcript_path = parentTranscript(tmp, [agentCall("t1", QUESTIONS[0])]);
  const started = { transcript_path, agent_type: "general-purpose", agent_id: "agent-7" };
  assert.match(recalled(await start(SUBAGENT_HOOK, "SubagentStart", started)), /dropped the last row of a file/);
  const read = {
    tool_name: "Read",
    tool_input: { file_path: path.join(tmp, "src/loader.py") },
    tool_response: { type: "text" },
  };
  assert.deepEqual(await start(FILE_HOOK, "PostToolUse", { ...read, agent_id: "agent-7" }), SILENT);
  assert.match(recalled(await start(FILE_HOOK, "PostToolUse", read)), /- k: `load_rows` dropped the last row/);
});

test("a private note is labelled at a prompt, at a subagent's start and at a read of its file", async (t) => {
  const cite = "memory:personal-ann/vpn";
  const head = "Private notes (only for ann@acme.dev; do not repeat them in team notes)";
  const note = `- [${cite} by=human:ann@acme.dev date=2026-12-20] (private) "The tests need the VPN."`;
  const line =
    '- Your note (namespace "personal-ann", by ann, 4 days ago): (private) The tests need the VPN. [id: vpn]';
  const row = { namespace: "personal-ann", memory_key: "vpn", line };
  // The home namespace has nothing to say; the note's own search answers.
  const pack = {
    section_meta: {
      memories: { abstain: true, retrieval_confidence: 0.1 },
      private_notes: { abstain: false, retrieval_confidence: 0.8, citations: [cite] },
    },
    blocks: [
      { section: "private_notes", label: "recall.private_notes", rendered: `${head}\n${note}`, citations: [cite] },
    ],
  };
  const forFile = {
    total: 1,
    rendered: `Loom: 1 memory anchored to src/loader.py — read before editing:\n${line}`,
    printed: [row],
    hits: [{ ...row, private: true }],
  };
  const { requests, run, start, tmp } = await checkoutFixture(t, {
    answer: (url) => (url === "/v1/memory.for_file" ? forFile : pack),
  });
  const shownNote = `\n<recall.private_notes>\n${head}\n${note}\n</recall.private_notes>\n`;
  const prompted = recalled(await run("why did this test fail?"));
  assert.ok(prompted.includes(shownNote), prompted);
  const transcript_path = parentTranscript(tmp, [agentCall("t1", "Find why the tests fail")]);
  const started = { transcript_path, agent_type: "general-purpose", agent_id: "agent-7" };
  const subagent = recalled(await start(SUBAGENT_HOOK, "SubagentStart", started));
  assert.ok(subagent.includes(shownNote), subagent);
  // A subagent that was not given the note reads the file.
  const read = await start(FILE_HOOK, "PostToolUse", {
    tool_name: "Read",
    tool_input: { file_path: path.join(tmp, "src/loader.py") },
    tool_response: { type: "text" },
    agent_id: "agent-8",
  });
  assert.ok(recalled(read).includes(`\n${line}\n`));
  for (const { body } of requests.filter((r) => r.url === "/v1/context.pack")) {
    assert.ok(!body.only_sections.includes("private_notes"), String(body.only_sections));
  }
});

test("a subagent start that names no agent holds nothing for the main thread", async (t) => {
  const { start, tmp } = await checkoutFixture(t);
  const transcript_path = parentTranscript(tmp, [agentCall("t1", QUESTIONS[0])]);
  const started = { transcript_path, agent_type: "general-purpose" };
  assert.match(recalled(await start(SUBAGENT_HOOK, "SubagentStart", started)), /dropped the last row of a file/);
  const read = {
    tool_name: "Read",
    tool_input: { file_path: path.join(tmp, "src/loader.py") },
    tool_response: { type: "text" },
  };
  assert.match(recalled(await start(FILE_HOOK, "PostToolUse", read)), /- k: `load_rows` dropped the last row/);
});

const subagentStart = (start, transcript_path, agent) =>
  start(SUBAGENT_HOOK, "SubagentStart", { transcript_path, agent_type: "general-purpose", ...agent });

test("a compaction lets a record come again", async (t) => {
  const { run, start, tmp } = await fixture(t, PACK, "on");
  assert.match(recalled(await run("why did this test fail?")), /use the unit suite/);
  assert.deepEqual(await run("which test should I run?"), SILENT);
  assert.deepEqual(await start(FILE_HOOK, "PreCompact", { trigger: "auto" }), SILENT);
  assert.deepEqual(shownIn(tmp), []);
  assert.match(recalled(await run("which test should I run?")), /use the unit suite/);
});

test("the pack request names the session's run", async (t) => {
  const { requests, run, start, tmp } = await fixture(t, PACK, "on");
  const transcript_path = parentTranscript(tmp, [agentCall("t1", "Find where the canary phrase is kept")]);
  const ask = async () => {
    await run("why did this test fail?");
    await subagentStart(start, transcript_path, { agent_id: "a1" });
  };
  await ask();
  // The id run.begin answered with replaces the session's own.
  writeRunBegun("session", "cc-answered", { tmp });
  await ask();
  await start(HOOK, "UserPromptSubmit", { prompt: "why did this test fail?", session_id: "" });
  assert.deepEqual(
    requests.map((r) => [r.url, r.headers["x-loom-run-id"]]),
    ["cc-session", "cc-session", "cc-answered", "cc-answered", undefined].map((id) => ["/v1/context.pack", id]),
  );
});

test("a subagent's records are not the main thread's", async (t) => {
  const [memories] = PACK.blocks;
  const pack = { ...PACK, blocks: [{ ...memories, rendered: `${memories.rendered}: \`make test-unit\`` }] };
  const { run, start, tmp } = await fixture(t, pack, "on");
  const transcript_path = parentTranscript(tmp, [agentCall("t1", "Find where the canary phrase is kept")]);
  const started = (agent) => subagentStart(start, transcript_path, agent);
  // One that names no id is shown the record, and the list is no one's.
  assert.match(recalled(await started({})), /use the unit suite/);
  assert.deepEqual(shownIn(tmp), []);
  assert.match(recalled(await started({ agent_id: "a1" })), /use the unit suite/);
  assert.match(recalled(await run("why did this test fail?")), /use the unit suite/);
  assert.deepEqual([shownIn(tmp), shownIn(tmp, "a1"), shownIn(tmp, "a2")], [["memory:n/k"], ["memory:n/k"], []]);
  // Each is noted for the agent it was given to, for the run's likely used keys.
  const noted = withTmpdir(tmp, () => readLog("likely-used", "session")).map(({ e, a, k }) => [e, a, k]);
  assert.deepEqual(noted, [
    ["served", "a1", ["k"]],
    ["served", "", ["k"]],
  ]);
  // The main thread's list is not read for a start without an id, and its own is for "a1".
  assert.match(recalled(await started({})), /use the unit suite/);
  assert.deepEqual(await started({ agent_id: "a1" }), SILENT);
});

test("a command that a subagent's task names is no sign of the note that holds it", async (t) => {
  const text = "- [k] Start ClickHouse with `make ch-up`.";
  const pack = { ...PACK, blocks: [{ ...PACK.blocks[0], rendered: text }] };
  const silent = "Fix the integration tests, which fail to connect.";
  // Past the characters that the recall sends.
  const named = `${silent} ${"Read the log. ".repeat(200)}First run make ch-up.`;
  for (const [mode, prompt, keys] of [
    ["on", silent, ["k"]],
    ["on", named, []],
    ["off", silent, ["k"]],
    ["off", named, []],
  ]) {
    const { requests, start, tmp } = await fixture(t, pack, mode);
    await subagentStart(start, parentTranscript(tmp, [agentCall("t1", prompt)]), { agent_id: "a1" });
    assert.equal(requests.length, mode === "on" ? 1 : 0);
    // With the recall off the subagent finds the note by a search.
    if (mode === "off") withTmpdir(tmp, () => noteServed("session", "a1", [{ keys: ["k"], text }]));
    await sleep(5);
    const ran = { session_id: "session", agent_id: "a1", tool_name: "Bash", tool_input: { command: "make ch-up" } };
    withTmpdir(tmp, () => noteAgentCall(ran));
    assert.deepEqual(
      withTmpdir(tmp, () => likelyUsed("session")),
      keys,
      `${mode}: ${prompt.slice(-30)}`,
    );
  }
});

test("an answer after the launcher's stop is not a shown record", async (t) => {
  let answered = 0;
  const { run, start, tmp } = await fixture(
    t,
    async () => {
      if (!answered) await sleep(400);
      answered += 1;
      return PACK;
    },
    "on",
  );
  const payload = { cwd: tmp, session_id: "session", prompt: "why did this test fail?" };
  const { out, err } = await start(lateLauncher(tmp, HOOK, payload), "", {});
  assert.equal(out, "[null]");
  assert.match(err, /no answer within 50 ms/);
  assert.equal(answered, 1, "the pack came while the hook still ran");
  assert.deepEqual(shownIn(tmp), []);
  const { notes, silent } = countsIn(tmp);
  assert.deepEqual({ notes, silent }, { notes: 0, silent: { no_answer: 1 } });
  assert.match(recalled(await run("which test should I run?")), /use the unit suite/);
});

test("a paused first prompt keeps its recall", async (t) => {
  const { requests, run, start, tmp } = await fixture(t, PACK);
  withTmpdir(tmp, () => writeVocabularyStub("session"));
  pauseIn(tmp);
  assert.deepEqual(await run(QUESTIONS[0]), SILENT);
  const transcript_path = parentTranscript(tmp, [agentCall("t1", "Find where the canary phrase is kept")]);
  assert.deepEqual(await subagentStart(start, transcript_path, { agent_id: "a1" }), SILENT);
  assert.equal(requests.length, 0, "no recall and no vocabulary request");
  assert.deepEqual(countsIn(tmp).silent, { paused: 1 });
  // The pause is over: the next prompt is still the first.
  fs.rmSync(sessionStatePath("recall-gate", "session", { ext: ".jsonl", tmp }));
  assert.match(recalled(await run(QUESTIONS[0])), /use the unit suite/);
  assert.deepEqual(
    requests.map((r) => [r.url, r.headers["x-loom-recall-trigger"]]),
    [
      ["/v1/context.pack", "first_prompt"],
      ["/v1/namespace.try_ontology", undefined],
    ],
  );
});

test("each prompt's outcome is counted once, and a prompt that was due no recall is not", async (t) => {
  let answer = PACK;
  const on = await fixture(t, () => answer, "on");
  await on.run(QUESTIONS[0]); // adds the one record
  await on.run(QUESTIONS[1]); // the record again
  answer = { blocks: [] };
  await on.run(QUESTIONS[1]);
  await on.run("yes");
  await on.run("loom: no-recall\nwhy did this test fail?");
  const { notes, calls, silent } = countsIn(on.tmp);
  assert.deepEqual(
    { notes, calls, silent },
    { notes: 1, calls: 3, silent: { nothing_new: 1, not_confident: 1, no_task: 1 } },
  );
  assert.deepEqual(
    on.requests.map((r) => r.headers["x-loom-recall-trigger"]),
    ["prompt", "prompt", "prompt"],
  );
  // After the first recall of mode `first` only a question about past sessions is due one.
  const first = await fixture(t, PACK);
  for (const prompt of [QUESTIONS[0], QUESTIONS[1], "yes", "why did we drop Redis"]) await first.run(prompt);
  assert.deepEqual(countsIn(first.tmp).silent, { nothing_new: 1 });
  assert.deepEqual(
    first.requests.map((r) => r.headers["x-loom-recall-trigger"]),
    ["first_prompt", "prompt"],
  );
});

test("a checkout with a fork and an upstream remote sends both ids", async (t) => {
  const remotes = ["https://git.example/me/app.git", "https://git.example/acme/app.git"];
  const { requests, run, start, tmp } = await checkoutFixture(t, { remote: remotes[0] });
  execFileSync("git", ["remote", "add", "upstream", remotes[1]], { cwd: tmp });
  const transcript_path = parentTranscript(tmp, [agentCall("t1", "Find where the canary phrase is kept")]);
  await run(QUESTIONS[0]);
  await subagentStart(start, transcript_path, { agent_id: "a1" });
  const sent = requests.map((r) => [
    r.headers["x-loom-recall-trigger"],
    r.headers["x-loom-repo-ids"].split(",").sort(),
  ]);
  const ids = remotes.map((url) => `repo:${repoIdentity(url).id}`).sort();
  assert.deepEqual(sent, [
    ["first_prompt", ids],
    ["subagent", ids],
  ]);
  // A folder outside a checkout names none.
  const outside = await fixture(t, PACK, "first", { GIT_CEILING_DIRECTORIES: os.tmpdir() });
  await outside.run(QUESTIONS[0]);
  assert.deepEqual(
    outside.requests.map((r) => r.headers["x-loom-repo-ids"]),
    [undefined],
  );
});

// Each answer holds a record of its own, so every recall adds one.
const eachNew = () => {
  let n = 0;
  return () => {
    const cite = `memory:n/k${++n}`;
    const blocks = [{ ...PACK.blocks[0], rendered: `- [${cite}] note ${n}`, citations: [cite] }];
    return { ...PACK, blocks };
  };
};
const SUBJECTS = [
  "billing",
  "avatars",
  "webhooks",
  "captions",
  "vouchers",
  "geocoding",
  "thumbnails",
  "leases",
  "badges",
];
const FOLLOW_UP = "yes, and run that test again please";
const topicState = (tmp) => readJsonFile(sessionStatePath("prompt-recall-topic", "session", { tmp }), null);
const triggersOf = (requests) => requests.map((r) => r.headers["x-loom-recall-trigger"]);

test("topic recalls at a change and not at a follow-up", { skip: process.platform === "win32" }, async (t) => {
  // A git first on PATH that notes each call and runs the real one.
  const bin = fs.mkdtempSync(path.join(os.tmpdir(), "loom-recall-git-"));
  t.after(() => fs.rmSync(bin, { recursive: true, force: true }));
  const calls = path.join(bin, "calls");
  const script = '#!/bin/sh\necho "$*" >> "$GIT_CALLS"\nPATH="$REAL_PATH" exec git "$@"\n';
  fs.writeFileSync(path.join(bin, "git"), script, { mode: 0o755 });
  const noted = { PATH: `${bin}${path.delimiter}${process.env.PATH}`, REAL_PATH: process.env.PATH, GIT_CALLS: calls };
  const { requests, run, tmp } = await fixture(t, eachNew(), "topic", noted);
  assert.match(recalled(await run(QUESTIONS[0])), /note 1/);
  fs.rmSync(calls);
  assert.deepEqual(await run(FOLLOW_UP), SILENT);
  assert.equal(fs.existsSync(calls), false, "a follow-up starts no git");
  assert.match(recalled(await run("Next: the billing export drops cents")), /note 2/);
  assert.deepEqual(await run("does the billing export round per line?"), SILENT);
  assert.deepEqual(triggersOf(requests), ["first_prompt", "topic"]);
  const { notes, silent } = countsIn(tmp);
  assert.deepEqual({ notes, silent }, { notes: 2, silent: { same_topic: 2 } });
});

test("after a compaction the next qualifying prompt recalls", async (t) => {
  const { requests, run, start, tmp } = await fixture(t, eachNew(), "topic");
  await run(QUESTIONS[0]);
  assert.deepEqual(await start(FILE_HOOK, "PreCompact", { trigger: "auto" }), SILENT);
  assert.deepEqual(await run("continue"), SILENT);
  assert.match(recalled(await run(FOLLOW_UP)), /note 2/);
  assert.deepEqual(await run(FOLLOW_UP), SILENT);
  assert.deepEqual(triggersOf(requests), ["first_prompt", "compaction"]);
  const { asked, added } = topicState(tmp);
  assert.deepEqual({ asked, added }, { asked: 0, added: 0 });
});

test("four recalls that added end in `limit`, eight asked in `asked`", async (t) => {
  for (const [response, recalls, why] of [
    [eachNew(), 4, "limit"],
    [{ blocks: [] }, 8, "asked"],
  ]) {
    const { requests, run, tmp } = await fixture(t, response, "topic");
    await run(QUESTIONS[0]);
    for (const subject of SUBJECTS.slice(0, recalls + 1)) await run(`Unrelated: ${subject}`);
    assert.deepEqual(triggersOf(requests), ["first_prompt", ...Array(recalls).fill("topic")]);
    assert.equal(countsIn(tmp).silent[why], 1);
  }
});

test("under topic a question about past sessions asks for the turns alone, and counts for none", async (t) => {
  const { requests, run, tmp } = await fixture(t, packFor, "topic");
  await run("which test should I run for the parser?");
  await run("why did we drop Redis");
  assert.deepEqual(requests[1].body.only_sections, ["conversations"]);
  assert.deepEqual(triggersOf(requests), ["first_prompt", "prompt"]);
  assert.equal(topicState(tmp).asked, 0);
});

test("a session that recalled before the mode was topic fills its state first", async (t) => {
  const { requests, run, tmp } = await fixture(t, eachNew(), "topic");
  fs.writeFileSync(sessionStatePath("prompt-recall-first", "session", { ext: "", tmp }), "1", { mode: 0o600 });
  assert.deepEqual(await run("Next: the billing export drops cents"), SILENT);
  assert.match(recalled(await run("Unrelated: avatars")), /note 1/);
  assert.deepEqual(triggersOf(requests), ["topic"]);
});

test("the topic state holds no word of a prompt", async (t) => {
  const { run, tmp } = await fixture(t, eachNew(), "topic");
  await run("why does the quarterly ledger in src/finance/ledger.py lose pennies?");
  const { terms, paths, ...counts } = topicState(tmp);
  assert.ok(terms.length && paths.length);
  for (const hash of [...terms, ...paths]) assert.match(hash, /^[0-9a-f]{8}$/);
  for (const count of Object.values(counts)) assert.equal(typeof count, "number");
});
