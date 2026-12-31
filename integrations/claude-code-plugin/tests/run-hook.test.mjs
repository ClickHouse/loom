import "./temp-home.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import {
  appendRecalledStash,
  beginBody,
  completeBody,
  lastAssistantText,
  markedBegin,
  parentRunOf,
  readRecalledStash,
  readRunState,
  relayContext,
  retainFor,
  runIdFor,
  servedMemoryKeys,
  statusFor,
  writeRunBegun,
} from "../lib/run-hook.mjs";
import { spawn } from "node:child_process";
import fs from "node:fs";
import http from "node:http";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { durablePath, writeDurable } from "../lib/durable-state.mjs";
import { OFF_GOAL, offAllows } from "../lib/off-record-gate.mjs";
import { newRecord } from "../lib/session-lineage.mjs";
import { pluginVersion } from "../lib/server-version.mjs";
import { hostEnv, withEnv } from "./host-env.mjs";

const scope = { org: "o", namespace: "coding", agent: "claude-code", project: "loom", tags: ["project:loom"] };

test("runIdFor derives a stable ledger key from the session", () => {
  assert.equal(runIdFor("abc-123"), "cc-abc-123");
  assert.equal(runIdFor(""), "");
  assert.equal(runIdFor(undefined), "");
});

test("beginBody uses the first prompt as the goal, bounded", () => {
  const long = "x".repeat(9000);
  const b = beginBody(scope, { session_id: "s1", cwd: "/repo" }, long);
  assert.equal(b.run_id, "cc-s1");
  assert.equal(b.session_id, "s1");
  assert.equal(b.goal.length, 2000);
  assert.equal(b.user_request.length, 8000);
  assert.equal(b.environment, "claude-code");
  assert.equal(b.metadata.project, "loom");
  assert.equal(beginBody(scope, { session_id: "s1" }, "   ").goal, "(empty prompt)");
});

test("completeBody never credits memories and maps the end reason", () => {
  const c = completeBody(scope, { session_id: "s1", reason: "clear" }, "Done: pinned the image.");
  assert.equal(c.run_id, "cc-s1");
  assert.equal(c.status, "completed");
  assert.equal(c.outcome, "none");
  assert.equal(c.final_response, "Done: pinned the image.");
  assert.equal(c.metadata.session_end_reason, "clear");
  assert.equal(c.memories_used, undefined);
  assert.equal(statusFor("error"), "failed");
  assert.equal(statusFor("prompt_input_exit"), "completed");
});

test("completeBody carries store_writes", () => {
  // The counts lib/store-writes.mjs kept, which loom-run reads at SessionEnd.
  const counts = { client: "claude-code", loom: 1, native: null, harness: null };
  const on = { off: false, everOff: false, spans: [] };
  const end = { session_id: "sw1", reason: "exit" };
  assert.deepEqual(completeBody(scope, end, "x", {}, [], on, counts).metadata.store_writes, counts);
  assert.equal("store_writes" in completeBody(scope, end, "x", {}, [], on, null).metadata, false);
  // A session that ever went off sends none.
  const once = { off: false, everOff: true, spans: [[1, 2]] };
  assert.equal("store_writes" in completeBody(scope, end, "x", {}, [], once, counts).metadata, false);
});

test("a run's metadata says what the session recalls under, and at its close what its recall did", () => {
  const begin = withEnv({ LOOM_PROMPT_RECALL: "on", LOOM_RECALL_HOLDOUT: "100" }, () =>
    beginBody(scope, { session_id: "s1" }, "fix the parser"),
  );
  const { plugin_version, recall_mode, recall_arm } = begin.metadata;
  assert.deepEqual([plugin_version, recall_mode, recall_arm], [pluginVersion(), "on", "holdout"]);
  const recall = { recall_gate: { v: 1, since: 1 }, subagents: null };
  const close = (view) =>
    completeBody(scope, { session_id: "s1", reason: "exit" }, "x", {}, [], view, null, { commits: [], recall });
  const { metadata, ...body } = close(null);
  assert.deepEqual(metadata, { session_end_reason: "exit", ...recall });
  assert.deepEqual([body.commits, "recall" in body], [[], false]);
  // Neither for a session that is or was off the record.
  for (const view of [offNow, wasOff]) {
    const off = close(view);
    assert.deepEqual(Object.keys(off.metadata), ["session_end_reason", "off_record", "off_record_spans"]);
    assert.equal("recall" in off, false);
  }
});

test("lastAssistantText picks the final non-sidechain text block", () => {
  const objs = [
    { type: "user", message: { content: "hi" } },
    { type: "assistant", message: { content: [{ type: "text", text: "first" }] } },
    { type: "assistant", isSidechain: true, message: { content: [{ type: "text", text: "subagent" }] } },
    { type: "assistant", message: { content: [{ type: "tool_use", name: "Bash" }] } },
    {
      type: "assistant",
      message: {
        content: [
          { type: "text", text: " last  " },
          { type: "text", text: "line2" },
        ],
      },
    },
  ];
  assert.equal(lastAssistantText(objs), "last\nline2");
  // The client's report of a failed request is not the model's reply.
  const failed = {
    type: "assistant",
    isApiErrorMessage: true,
    message: { content: [{ type: "text", text: "API Error: 529" }] },
  };
  assert.equal(lastAssistantText([...objs, failed]), "last\nline2");
  assert.equal(lastAssistantText([]), "");
  assert.equal(lastAssistantText([{ type: "assistant", message: { content: "plain string" } }]), "plain string");
});

test("completeBody passes LOOM_PLUGIN_RUN_RETAIN through only when it names a mode", () => {
  const scope = { org: "o", namespace: "n" };
  const none = completeBody(scope, { session_id: "s1", reason: "clear" }, "", {});
  assert.equal("retain" in none, false);
  const bad = completeBody(scope, { session_id: "s1", reason: "clear" }, "", { LOOM_PLUGIN_RUN_RETAIN: "delete" });
  assert.equal("retain" in bad, false);
  const ok = completeBody(scope, { session_id: "s1", reason: "clear" }, "", { LOOM_PLUGIN_RUN_RETAIN: " Expire " });
  assert.equal(ok.retain, "expire");
  assert.equal(retainFor({ LOOM_PLUGIN_RUN_RETAIN: "demote" }), "demote");
});

test("run.complete carries what the session's tools SERVED as recalled_keys, never as memories_used", () => {
  const c = completeBody(scope, { session_id: "s1", reason: "exit" }, "Espresso.", {}, [
    "coffee_type",
    "coffee_type",
    " ",
    "where_i_live",
  ]);
  assert.deepEqual(c.recalled_keys, ["coffee_type", "where_i_live"]);
  assert.equal(c.memories_used, undefined, "reliance stays the agent's own label");
  assert.equal(
    completeBody(scope, { session_id: "s1", reason: "exit" }, "x").recalled_keys,
    undefined,
    "nothing served: no field",
  );
});

test("servedMemoryKeys reads a loom_search payload, a memory.get result, or a bare list; chunks are not memories", () => {
  const search = {
    structuredContent: {
      memory: {
        results: [
          { memory_key: "coffee_type", source: "fact" },
          { memory_key: "chunk:df59:0", source: "chunk" },
          { memory_key: "coffee_type" },
        ],
      },
    },
  };
  assert.deepEqual(servedMemoryKeys(search), ["coffee_type"]);
  assert.deepEqual(servedMemoryKeys({ found: true, memory_key: "where_i_live", value: "xyz" }), ["where_i_live"]);
  assert.deepEqual(servedMemoryKeys({ found: false }), []);
  assert.deepEqual(servedMemoryKeys({ results: [{ memory_key: "a" }, { memory_key: "b" }] }), ["a", "b"]);
  assert.deepEqual(servedMemoryKeys(null), []);
  // The run never names a private note.
  const own = { memory_key: "rent", private: true };
  const beside = { memory: { results: [{ memory_key: "a" }], private_results: [own] } };
  assert.deepEqual(servedMemoryKeys({ structuredContent: beside }), ["a"]);
  assert.deepEqual(servedMemoryKeys({ ...own, found: true }), []);
  // Nor a per-item decision, served only to the people its item's list admits.
  const decision = { memory_key: "decision:80f1aa386b833097~864218edc82090a5", access: "per_item" };
  assert.deepEqual(servedMemoryKeys({ structuredContent: { memory: { results: [{ memory_key: "a" }, decision] } } }), [
    "a",
  ]);
  assert.deepEqual(servedMemoryKeys({ ...decision, found: true }), []);
});

test("the close carries the likely used keys only when there are some, and none while off", () => {
  const end = { session_id: "s1", reason: "exit" };
  const close = (view, extras) => completeBody(scope, end, "x", {}, [], view, null, extras);
  assert.deepEqual(close(null, { memories_likely_used: ["ch-port"] }).memories_likely_used, ["ch-port"]);
  assert.equal("memories_likely_used" in close(null, {}), false);
  const off = close(offNow, { memories_likely_used: ["ch-port"] });
  assert.equal("memories_likely_used" in off, false);
  assert.ok(offAllows("run.complete", off));
  for (const field of ["memories_likely_used", "memories_misled"]) {
    assert.equal(offAllows("run.complete", { ...off, [field]: ["ch-port"] }), false, field);
  }
});

test("the recalled stash accumulates per session and reads back deduped", () => {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "loom-recalled-"));
  assert.deepEqual(readRecalledStash("sess-1", tmp), []);
  appendRecalledStash("sess-1", ["coffee_type"], tmp);
  appendRecalledStash("sess-1", ["where_i_live", "coffee_type"], tmp);
  assert.deepEqual(readRecalledStash("sess-1", tmp), ["coffee_type", "where_i_live"]);
  assert.deepEqual(readRecalledStash("sess-2", tmp), [], "another session sees nothing");
});

test("run.begin and run.complete bodies carry no secret the session typed", () => {
  const secret = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8";
  const begin = JSON.stringify(beginBody(scope, { session_id: "s1" }, `deploy with ${secret}`));
  const done = JSON.stringify(completeBody(scope, { session_id: "s1", reason: "exit" }, `used ${secret}`));
  for (const body of [begin, done]) {
    assert.ok(!body.includes(secret.slice(4)), body);
    assert.ok(body.includes("[redacted]"), body);
  }
});

const offNow = { off: true, everOff: true, spans: [[1, null]] };
const wasOff = {
  off: false,
  everOff: true,
  spans: [
    [1, 2],
    [3, 4],
  ],
};

test("a fork's begin continues the run of the session it was made from; a resume its own", () => {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "loom-parent-run-"));
  const env = { HOME: os.homedir() };
  const put = (sid, parent) =>
    writeDurable(durablePath("sessions", sid, { env }), {
      ...newRecord({ session_id: sid }, 1, "claude-code"),
      parent,
    });
  put("fork-1", "reader-1");
  put("plain-1", "");
  put("self-1", "self-1");
  const opts = { tmp, client: "claude-code", env };
  assert.equal(parentRunOf("fork-1", opts), "cc-reader-1");
  // The id the parent's begin answered wins over the derived one.
  writeRunBegun("reader-1", "run-from-server", { tmp });
  assert.equal(parentRunOf("fork-1", opts), "run-from-server");
  assert.equal(parentRunOf("plain-1", opts), "");
  assert.equal(parentRunOf("self-1", opts), "");
  assert.equal(parentRunOf("no-record", opts), "");
  // A parent run is no checkout fact: the mark of a session off the record keeps it.
  assert.ok(
    offAllows("run.begin", {
      ...markedBegin(beginBody(scope, { session_id: "fork-1" }, "x", offNow), offNow),
      parent_run: "cc-reader-1",
    }),
  );
});

const claims = (o) => Buffer.from(JSON.stringify(o)).toString("base64url");
const TOKEN = `${claims({ alg: "none" })}.${claims({ org: "acme", namespaces: ["dev"], sub: "dev" })}.sig`;
const CODEX_RUN = fileURLToPath(new URL("../../codex-plugin/hooks/loom-run.mjs", import.meta.url));

test("a fork's begin names its parent's run, and goes again without it when the server refuses the link", async (t) => {
  const dir = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "loom-parent-begin-")));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  writeDurable(durablePath("sessions", "fork-2", { env: { HOME: dir } }), {
    ...newRecord({ session_id: "fork-2" }, 1, "codex"),
    parent: "reader-2",
  });
  const begins = [];
  const server = http.createServer((req, res) => {
    let raw = "";
    req.on("data", (c) => (raw += c));
    req.on("end", () => {
      const body = JSON.parse(raw || "{}");
      if (req.url === "/v1/run.begin") begins.push(body);
      const refused = req.url === "/v1/run.begin" && body.parent_run;
      res.writeHead(refused ? 404 : 200, { "content-type": "application/json" });
      res.end(JSON.stringify(refused ? { detail: { code: "NO_RUN" } } : { run_id: body.run_id }));
    });
  });
  await new Promise((r) => server.listen(0, "127.0.0.1", r));
  t.after(() => {
    server.closeAllConnections();
    server.close();
  });
  const env = hostEnv({
    PATH: process.env.PATH,
    HOME: dir,
    TMPDIR: dir,
    LOOM_BASE_URL: `http://127.0.0.1:${server.address().port}`,
    LOOM_API_KEY: TOKEN,
  });
  await new Promise((resolve) => {
    const child = spawn(process.execPath, [CODEX_RUN, "UserPromptSubmit", "codex"], { cwd: dir, env });
    child.on("close", resolve);
    child.stdin.end(
      JSON.stringify({ hook_event_name: "UserPromptSubmit", session_id: "fork-2", prompt: "fix the bug", cwd: dir }),
    );
  });
  assert.deepEqual(
    begins.map((b) => [b.run_id, b.parent_run]),
    [
      ["cx-fork-2", "cx-reader-2"],
      ["cx-fork-2", undefined],
    ],
  );
});

test("withheld begin and marked complete", () => {
  const begin = beginBody(scope, { session_id: "s1", cwd: "/repo" }, "loom: off-record\nfix the secret parser", offNow);
  assert.equal(begin.goal, OFF_GOAL);
  assert.equal(begin.user_request, "");
  assert.equal(begin.metadata.off_record, true);
  assert.equal(begin.metadata.off_record_spans, 1);
  assert.ok(offAllows("run.begin", begin));
  const done = completeBody(scope, { session_id: "s1", reason: "exit" }, "the secret answer", {}, ["k1"], offNow);
  assert.equal(done.final_response, "");
  assert.equal("recalled_keys" in done, false);
  assert.equal(done.metadata.off_record, true);
  assert.ok(offAllows("run.complete", done));
  // The gate lets nothing else out: a body that names what was said is refused.
  assert.equal(offAllows("run.complete", { ...done, final_response: "x" }), false);
  assert.equal(offAllows("run.begin", { ...begin, goal: "fix it" }), false);
  assert.equal(offAllows("memory.set", { metadata: { off_record: true } }), false);
});

test("a resumed ever-off session's begin keeps the mark", () => {
  const begin = beginBody(scope, { session_id: "s1" }, "loom: on-record\nfix the parser", wasOff);
  assert.equal(begin.goal, "fix the parser");
  assert.equal(begin.metadata.off_record, true);
  assert.equal(begin.metadata.off_record_spans, 2);
  const done = completeBody(scope, { session_id: "s1", reason: "exit" }, "Fixed.", {}, [], wasOff);
  assert.equal(done.final_response, "Fixed.");
  assert.equal(done.metadata.off_record, true);
  // A session that never went off is sent as it always was.
  const plain = beginBody(scope, { session_id: "s1" }, "fix the parser");
  assert.equal("off_record" in plain.metadata, false);
});

test("the SessionEnd re-ask is withheld while off", () => {
  // The body a prompt kept before the session went off still names its prompt.
  const kept = beginBody(scope, { session_id: "s1" }, "fix the secret parser");
  const reasked = markedBegin(kept, offNow);
  assert.equal(reasked.goal, OFF_GOAL);
  assert.equal(reasked.user_request, "");
  assert.ok(offAllows("run.begin", reasked));
  assert.equal(markedBegin(kept, null), kept);
});

test("a begin names the checkout's repository and keeps presence off", () => {
  const repo = { canonical: "github.com/acme/api", id: "e1dcaa3496", slug: "acme/api" };
  const b = beginBody({ ...scope, repo }, { session_id: "s1" }, "fix the parser");
  assert.equal(b.repo, "github.com/acme/api");
  // A begin that leaves presence out publishes the run beyond its namespace.
  assert.equal(b.presence, "off");
  assert.equal(beginBody(scope, { session_id: "s1" }, "fix the parser").repo, "");
});

test("an off session's begin withholds the checkout and keeps presence off", () => {
  const kept = {
    ...beginBody(scope, { session_id: "s1" }, "fix the parser"),
    presence: "on",
    branch: "fix/parser",
    head_sha: "a".repeat(40),
    base_commit: "b".repeat(40),
  };
  const off = markedBegin(kept, offNow);
  assert.equal(off.presence, "off");
  for (const key of ["branch", "head_sha", "base_commit"]) assert.equal(key in off, false, key);
  assert.ok(offAllows("run.begin", off));
  assert.equal(offAllows("run.begin", { ...off, branch: "fix/parser" }), false);
  assert.equal(offAllows("run.begin", { ...off, presence: "on" }), false);
  // A session that was off and is on again sends its checkout.
  assert.equal(markedBegin(kept, wasOff).branch, "fix/parser");
});

test("the run's state keeps the commit its begin started from, when it is a full commit id", (t) => {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "loom-run-begun-"));
  t.after(() => fs.rmSync(tmp, { recursive: true, force: true }));
  const sha = "c".repeat(40);
  writeRunBegun("s1", "cc-s1", { tmp, startHead: sha });
  assert.equal(readRunState("s1", tmp).start_head, sha);
  for (const bad of ["", "HEAD", "c".repeat(39), "--upload-pack=x", undefined]) {
    writeRunBegun("s2", "cc-s2", { tmp, startHead: bad });
    assert.equal("start_head" in readRunState("s2", tmp), false, String(bad));
  }
});

test("relayContext puts a workstream brief after the person's line, or after the agent's line when there is none", () => {
  const sw = { kind: "work" };
  const brief = "Loom workstream brief work/ledger-move (revision 3, saved 2 hours ago).";
  const only = "The user's prompt is only a Loom switch. Reply with this line, word for word, and nothing else: ";
  assert.equal(
    relayContext({ sw, person: "Loom: this session continues ledger-move.", agent: "", briefs: [brief] }, "codex"),
    `${only}Loom: this session continues ledger-move.\n${brief}`,
  );
  // A prompt with text after the switch and a due save line for the agent.
  assert.equal(
    relayContext({ sw: { ...sw, rest: "fix it" }, person: "P.", agent: "A.", briefs: [brief] }, "codex"),
    `A.\nStart your reply with this line, word for word, then answer the rest of the prompt: P.\n${brief}`,
  );
  assert.equal(relayContext({ sw: {}, person: "", agent: "A.", briefs: [brief] }, "codex"), `A.\n${brief}`);
  assert.equal(relayContext({ sw: {}, person: "", agent: "", briefs: [brief] }, "codex"), brief);
  assert.equal(relayContext({ sw: {}, person: "", agent: "" }, "codex"), "");
});

test("relayContext asks for every line of a person's line of several, under each lead", () => {
  const list = "Loom: open workstreams, most recently saved first.\nledger-move · 2 hours ago\nparser · 5 hours ago";
  const these = (lead) => `${lead.replace("this line", "these lines")}${list}`;
  assert.equal(
    relayContext({ sw: { kind: "work" }, person: list, agent: "" }, "codex"),
    these("The user's prompt is only a Loom switch. Reply with this line, word for word, and nothing else: "),
  );
  assert.equal(
    relayContext({ sw: { kind: "work", rest: "fix it" }, person: list, agent: "" }, "codex"),
    these("Start your reply with this line, word for word, then answer the rest of the prompt: "),
  );
  assert.equal(
    relayContext({ sw: { kind: "work", rest: "fix it" }, person: list, agent: "" }, "cline"),
    these("Tell the user this line, word for word: "),
  );
  assert.equal(
    relayContext({ sw: { kind: "work", rest: "fix it" }, block: true, person: list, agent: "" }, "codex"),
    these("Do not carry out the user's prompt. Reply with this line, word for word, and nothing else: "),
  );
});
