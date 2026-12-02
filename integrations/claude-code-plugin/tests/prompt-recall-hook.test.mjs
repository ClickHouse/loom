import "./temp-home.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import { execFileSync, spawn } from "node:child_process";
import fs from "node:fs";
import http from "node:http";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { changeCommit } from "../lib/session-memory.mjs";
import { hostEnv } from "./host-env.mjs";

const HOOK = fileURLToPath(new URL("../hooks/loom-prompt-recall.mjs", import.meta.url));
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
    req.on("end", () => {
      requests.push({ url: req.url, body: JSON.parse(body) });
      res.setHeader("content-type", "application/json");
      res.end(JSON.stringify(response));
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
  const run = (prompt) =>
    new Promise((resolve, reject) => {
      const child = spawn(process.execPath, [HOOK, "UserPromptSubmit"], { cwd: tmp, env });
      let out = "";
      let err = "";
      child.on("error", reject);
      child.stdout.on("data", (chunk) => (out += chunk));
      child.stderr.on("data", (chunk) => (err += chunk));
      child.on("close", (code) => resolve({ code, out, err }));
      child.stdin.end(JSON.stringify({ cwd: tmp, session_id: "session", prompt }));
    });
  return { requests, run, tmp };
}

for (const [name, response] of [
  ["an abstaining answer", { blocks: [], section_meta: { memories: { abstain: true } } }],
  ["a low-confidence answer", { ...PACK, section_meta: { memories: { retrieval_confidence: 0.2 } } }],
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

test("first-prompt recall emits an accepted answer once", async (t) => {
  const { requests, run } = await fixture(t, PACK);
  const first = await run("why did this test fail?");
  assert.equal(first.code, 0);
  assert.equal(first.err, "");
  assert.match(JSON.parse(first.out).hookSpecificOutput.additionalContext, /use the unit suite/);
  assert.deepEqual(await run("which test should I run?"), { code: 0, out: "", err: "" });
  assert.equal(requests.length, 1);
});

test("a record of code before a commit in the checkout's history is not recalled", async (t) => {
  const response = {
    section_meta: { memories: { abstain: false, retrieval_confidence: 0.8, session_changes: {} } },
    blocks: [
      {
        section: "memories",
        label: "recall.memories",
        rendered: [
          "- [memory:n/cause source=fact changed_in=aaaa] `load` in src/a.py drops the last row.",
          "- [memory:n/fix source=fact changed_in=aaaa] `load` dropped a row. Fixed in `load` in src/a.py.",
          "- [memory:n/unknown source=fact changed_in=bbbb] `save` in src/b.py never flushes.",
          "- [memory:n/pair source=fact] `load` in src/a.py and `Row.parse` in src/row.py change together.",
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
    text.includes(
      `- [memory:n/fix source=fact fixed_in=${fix.slice(0, 12)}, which this checkout holds] Fixed in \`load\``,
    ),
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
    "/loom:loom-status",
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
    "the option, in a memory install",
    "first",
    { CLAUDE_PLUGIN_OPTION_PROMPT_CONTEXT: "false", CLAUDE_PLUGIN_OPTION_MODE: "memory" },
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

const LINKED_PACK = {
  section_meta: {
    memories: {
      abstain: false,
      retrieval_confidence: 0.8,
      code_places: { "memory:n/k": [{ path: "src/loader.py", name: "pkg.loader::load_rows" }] },
    },
  },
  blocks: PACK.blocks,
};

/** A fixture whose session runs in a git checkout that holds src/loader.py,
 *  a clone of `remote` when it names one. */
async function checkoutFixture(t, switches = {}, remote = "https://git.example/acme/app.git") {
  const made = await fixture(t, LINKED_PACK, "first", switches);
  execFileSync("git", ["init", "-q"], { cwd: made.tmp });
  if (remote) execFileSync("git", ["remote", "add", "origin", remote], { cwd: made.tmp });
  fs.mkdirSync(path.join(made.tmp, "src"));
  fs.writeFileSync(path.join(made.tmp, "src/loader.py"), "def load_rows(): ...\n");
  return made;
}

test("a record linked to a file of the checkout is left to the read of that file", async (t) => {
  const { requests, run, tmp } = await checkoutFixture(t);
  assert.deepEqual(await run(QUESTIONS[0]), SILENT);
  assert.equal(requests.length, 1, "the pack is still asked for: it holds decisions and procedures too");
  // Left out, the record is still new to the session.
  const seen = fs.readdirSync(tmp).filter((name) => /prompt-recall-(?!first)/.test(name));
  assert.deepEqual(
    seen.map((name) => JSON.parse(fs.readFileSync(path.join(tmp, name), "utf8"))),
    [[]],
  );
});

for (const [name, prompt, switches] of [
  ["a prompt that names its file", "why does loader.py drop a row?", {}],
  ["a prompt that names its definition", "why does load_rows drop a row?", {}],
  ["a prompt that asks memory", "what did we decide about the row loader?", {}],
  ["the file hook off", QUESTIONS[0], { LOOM_FILE_CONTEXT: "off" }],
]) {
  test(`a record linked to a file of the checkout is recalled at the prompt: ${name}`, async (t) => {
    const { run } = await checkoutFixture(t, switches);
    const { out, err } = await run(prompt);
    assert.equal(err, "");
    assert.match(JSON.parse(out).hookSpecificOutput.additionalContext, /use the unit suite/);
  });
}

test("outside a clone of a repository, or without its file, a linked record is recalled at the prompt", async (t) => {
  const outside = await fixture(t, LINKED_PACK);
  fs.mkdirSync(path.join(outside.tmp, "src"));
  fs.writeFileSync(path.join(outside.tmp, "src/loader.py"), "def load_rows(): ...\n");
  assert.match((await outside.run(QUESTIONS[0])).out, /use the unit suite/);
  // A checkout with no remote names no repository: the file hook's lookup follows no link.
  const unnamed = await checkoutFixture(t, {}, "");
  assert.match((await unnamed.run(QUESTIONS[0])).out, /use the unit suite/);
  const without = await checkoutFixture(t);
  fs.rmSync(path.join(without.tmp, "src/loader.py"));
  assert.match((await without.run(QUESTIONS[0])).out, /use the unit suite/);
});
