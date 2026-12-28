// The run a hook write cites (`derived_from_run`): the one Claude Code's MCP connection
// reads under, so the server labels the write from the session's reads. A write refused
// for want of a run is noted once in the session, not sent again while the cause holds,
// and told once on the machine at the next prompt; a cited run the server has no record
// of is cited no more.
import "./temp-home.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import { spawn, spawnSync } from "node:child_process";
import fs from "node:fs";
import http from "node:http";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { hostEnv, withEnv } from "./host-env.mjs";
import { processIdentity, publishProject } from "../lib/mcp-project.mjs";
import { rowPost } from "../lib/repo-row.mjs";
import {
  derivationNotice,
  derivationRefused,
  derivationRefusedIn,
  derivationUnknown,
  noteConnectionRun,
  noteDerivationRefused,
  readRunId,
  runCitation,
  runLabelHeaders,
  sendCited,
  startConnectionRun,
} from "../lib/run-citation.mjs";
import { keepRunBegin, writeRunBegun } from "../lib/run-hook.mjs";
import { briefBody } from "../lib/session-brief.mjs";
import { sessionMemoryBody } from "../lib/session-memory.mjs";
import { sessionStatePath, writeJsonFile } from "../lib/tmp-state.mjs";
import { scratchpadAppendBody, setBody } from "../lib/working-memory.mjs";

const scope = { org: "acme", namespace: "coding", agent: "claude-code", project: "loom" };
const ON = { LOOM_RUN_LEDGER: "on" };
const NOTE = "working_memory.set";

/** A fresh temporary folder for one case's session state, and one for its durable markers. */
function dirs() {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "loom-derived-run-"));
  const tmp = path.join(root, "tmp");
  const durable = path.join(root, "durable");
  fs.mkdirSync(tmp);
  return { tmp, durable };
}

/** Claude Code's citation for `sid` with the ledger on, read from `tmp`. */
const cite = (sid, tmp, client = "claude-code") => runCitation(sid, { tmp, client, env: ON });

/** A session whose connection the helper opened, and whose begin was answered `answered`. */
function connected(sid, tmp, answered = `cc-${sid}`) {
  noteConnectionRun(sid, `cc-${sid}`, { tmp });
  if (answered !== null) writeRunBegun(sid, answered, { tmp });
}

/** A 422 refusal with `reason`, as the server answers it, with `more` in its detail. */
const refusal = (reason, more = {}, code = "VALIDATION_FAILED", status = 422) => ({
  status,
  body: { detail: { code, message: "m", reason, ...more } },
});
const PERSON_RULE = refusal("derivation_required", { setting: "label_person_writes" });
/** A memory window's turns, enough for sessionMemoryBody to send. */
const TURNS = [
  { role: "user", content: "remember that the build uses make for every target" },
  { role: "assistant", content: "noted, the build uses make for every target here" },
];

test("a write cites the run the session's connection reads under, once its begin was answered with that id", () => {
  const { tmp } = dirs();
  connected("s1", tmp);
  assert.deepEqual(cite("s1", tmp), { run: "cc-s1", cause: "" });
  // A run that ended stays cited: the server keeps its reads (SessionEnd keeps the id alone).
  writeJsonFile(sessionStatePath("run", "s1", { tmp }), { run_id: "cc-s1" });
  assert.equal(cite("s1", tmp).run, "cc-s1");
  assert.equal(readRunId("s1", { tmp, client: "claude-code", env: ON }), "cc-s1");
});

test("no run is cited for another client, with the ledger off, or for a run the connection does not read under", () => {
  const { tmp } = dirs();
  connected("s1", tmp);
  assert.deepEqual(cite("s1", tmp, "codex"), { run: "", cause: "no_run_client" });
  const off = runCitation("s1", { tmp, client: "claude-code", env: { LOOM_RUN_LEDGER: "off" } });
  assert.deepEqual(off, { run: "", cause: "ledger_off" });
  // The helper noted no run: it missed the session's context, or the session id is not one it sends.
  writeRunBegun("s2", "cc-s2", { tmp });
  assert.deepEqual(cite("s2", tmp), { run: "", cause: "connection_run" });
  noteConnectionRun("s3", "", { tmp });
  writeRunBegun("s3", "cc-s3", { tmp });
  assert.deepEqual(cite("s3", tmp), { run: "", cause: "connection_run" });
  // run.begin answered another id: the connection reads under a run the session did not open.
  connected("s4", tmp, "run-elsewhere");
  assert.deepEqual(cite("s4", tmp), { run: "", cause: "connection_run" });
  assert.equal(cite("", tmp).run, "");
});

test("a begin not answered yet and a begin the server refused each have their own cause", () => {
  const { tmp } = dirs();
  connected("s1", tmp, null);
  assert.deepEqual(cite("s1", tmp), { run: "", cause: "run_not_begun" });
  writeJsonFile(sessionStatePath("run", "s1", { tmp }), { attempted: true, body: {}, at: 1 });
  assert.equal(cite("s1", tmp).cause, "run_not_begun");
  writeJsonFile(sessionStatePath("run", "s1", { tmp }), { refused: true, why: "HTTP 403", at: 2 });
  assert.deepEqual(cite("s1", tmp), { run: "", cause: "run_refused", why: "HTTP 403" });
  // A read goes under the session's own run where its writes cite none.
  assert.equal(readRunId("s1", { tmp, client: "claude-code", env: ON }), "cc-s1");
});

test("a hook read names readRunId's run in its header, and none without a session", () => {
  const { tmp } = dirs();
  connected("s1", tmp);
  const opts = { tmp, client: "claude-code", env: ON };
  assert.deepEqual(runLabelHeaders("s1", opts), { "x-loom-run-id": "cc-s1" });
  assert.deepEqual(runLabelHeaders("", opts), {}, "no session, no label");
});

test("a /clear keeps the client's connection: the cleared session cites the run it reads under, never its own", () => {
  const { tmp } = dirs();
  connected("s1", tmp);
  // The first prompt after the clear begins the new session's own run.
  writeRunBegun("s2", "cc-s2", { tmp });
  startConnectionRun("s2", "s1", { tmp });
  assert.deepEqual(cite("s2", tmp), { run: "cc-s1", cause: "" });
  assert.equal(readRunId("s2", { tmp, client: "claude-code", env: ON }), "cc-s1");
  // Cleared again: the connection is still the first session's.
  startConnectionRun("s3", "s2", { tmp });
  assert.equal(cite("s3", tmp).run, "cc-s1");
  // A clear of a session whose helper noted no run: no citation, although the new run began.
  writeRunBegun("s5", "cc-s5", { tmp });
  noteConnectionRun("s5", "cc-s5", { tmp });
  startConnectionRun("s5", "s4", { tmp });
  assert.deepEqual(cite("s5", tmp), { run: "", cause: "connection_run" });
  // A client's first start drops a note an earlier client left; its helper notes the new one.
  connected("s6", tmp);
  startConnectionRun("s6", "", { tmp });
  assert.equal(cite("s6", tmp).cause, "connection_run");
  // A compaction keeps the session and its connection.
  connected("s7", tmp);
  startConnectionRun("s7", "s7", { tmp });
  assert.equal(cite("s7", tmp).run, "cc-s7");
  // A clear before the first prompt: the cleared session never asked to begin its run and
  // takes no more prompts, so the connection reads under no run the new session can cite.
  connected("s8", tmp, null);
  writeRunBegun("s10", "cc-s10", { tmp });
  startConnectionRun("s10", "s8", { tmp });
  assert.deepEqual(cite("s10", tmp), { run: "", cause: "connection_run" });
  // One that asked may still be answered (its SessionEnd asks again), and is cited once it is.
  writeJsonFile(sessionStatePath("run", "s8", { tmp }), { attempted: true, body: {}, at: 1 });
  assert.equal(cite("s10", tmp).cause, "run_not_begun");
  // Once its SessionEnd asked with no answer, nothing asks again: no run the new session can cite.
  writeJsonFile(sessionStatePath("run", "s8", { tmp }), { attempted: true, body: {}, at: 2, ended: true });
  assert.deepEqual(cite("s10", tmp), { run: "", cause: "connection_run" });
  writeRunBegun("s8", "cc-s8", { tmp });
  assert.deepEqual(cite("s10", tmp), { run: "cc-s8", cause: "" });
  // The session's own writes wait for its begin until it ended.
  connected("s11", tmp, null);
  writeJsonFile(sessionStatePath("run", "s11", { tmp }), { attempted: true, body: {}, at: 1, ended: true });
  assert.equal(cite("s11", tmp).cause, "run_not_begun");
});

test("a resumed session's prompt asks its begin again, so a session that kept its connection waits for it", () => {
  const { tmp } = dirs();
  connected("r1", tmp, null);
  writeJsonFile(sessionStatePath("run", "r1", { tmp }), {
    attempted: true,
    body: { run_id: "cc-r1" },
    at: 1,
    ended: true,
  });
  startConnectionRun("r2", "r1", { tmp });
  assert.equal(cite("r2", tmp).cause, "connection_run");
  const kept = keepRunBegin({ session_id: "r1", prompt: "p" }, () => scope, { tmp });
  assert.deepEqual([kept.retry, "ended" in kept], [true, false]);
  assert.equal(cite("r2", tmp).cause, "run_not_begun");
});

test("the SessionStart hook of a /clear hands the client's connection run to the new session, and its primer reads under it", async (t) => {
  const { tmp } = dirs();
  const home = path.dirname(tmp);
  // The client process (here this test, the hook's parent) ran s1, whose connection reads under cc-s1.
  const client = processIdentity(process.pid);
  assert.ok(
    withEnv({ HOME: home, USERPROFILE: home }, () => publishProject({ cwd: tmp, session_id: "s1" }, { client, tmp })),
  );
  connected("s1", tmp);
  // The run each primer's reads go under, as the server receives it.
  const primers = [];
  const loom = http.createServer((req, res) => {
    req.resume();
    req.on("end", () => {
      if (req.url === "/v1/context.pack") primers.push(req.headers["x-loom-run-id"]);
      res.writeHead(200, { "content-type": "application/json" });
      res.end("{}");
    });
  });
  await new Promise((r) => loom.listen(0, "127.0.0.1", r));
  t.after(() => {
    loom.closeAllConnections();
    loom.close();
  });
  const start = (session_id, source) =>
    new Promise((resolve) => {
      const child = spawn(
        process.execPath,
        [fileURLToPath(new URL("../hooks/loom-session-start.mjs", import.meta.url)), "SessionStart"],
        {
          env: hostEnv({
            PATH: process.env.PATH,
            HOME: home,
            TMPDIR: tmp,
            LOOM_BASE_URL: `http://127.0.0.1:${loom.address().port}`,
            LOOM_API_KEY: "x.y.z",
            LOOM_ORG: "acme",
          }),
          stdio: ["pipe", "ignore", "pipe"],
        },
      );
      let stderr = "";
      child.stderr.on("data", (c) => (stderr += c));
      child.on("close", (status) => resolve({ status, stderr }));
      child.stdin.end(JSON.stringify({ hook_event_name: "SessionStart", session_id, source, cwd: tmp }));
    });
  const cleared = await start("s2", "clear");
  assert.equal(cleared.status, 0, cleared.stderr);
  assert.deepEqual(cite("s2", tmp), { run: "cc-s1", cause: "" });
  // The cleared session's run has begun, so what the primer served labels the new session's writes.
  assert.deepEqual(primers, ["cc-s1"]);
  // A start in a client process that ran no session gets a new connection: a note left
  // under the session from an earlier client goes, and the new helper notes its own.
  for (const f of fs.readdirSync(tmp).filter((n) => n.startsWith("loom-mcp-project-"))) fs.rmSync(path.join(tmp, f));
  connected("s9", tmp);
  await start("s9", "resume");
  assert.equal(cite("s9", tmp).cause, "connection_run");
  // A session's first start reads under its own run, which has not begun: the server records none.
  await start("s12", "startup");
  assert.deepEqual(primers, ["cc-s1", "cc-s9", "cc-s12"]);
});

test("the body builders carry derived_from_run only when given, and keep run_id", () => {
  assert.equal("derived_from_run" in setBody(scope, "loom", "note"), false);
  assert.equal(setBody(scope, "loom", "note", "cc-s1").derived_from_run, "cc-s1");
  const writtenAt = "2026-09-12T10:02:33.000Z";
  assert.equal("derived_from_run" in scratchpadAppendBody(scope, "cc-s1", "line", { writtenAt }), false);
  const pad = scratchpadAppendBody(scope, "cc-s1", "line", { writtenAt, derivedFromRun: "cc-s0" });
  assert.deepEqual([pad.run_id, pad.derived_from_run, pad.addition], ["cc-s1", "cc-s0", "- 10:02Z line"]);
  const brief = { key: "k", sessionId: "s1", runId: "run-elsewhere", events: [], cursor: 1 };
  assert.equal("derived_from_run" in briefBody(scope, brief), false);
  const cited = briefBody(scope, { ...brief, derivedFromRun: "cc-s1" });
  assert.deepEqual([cited.run_id, cited.derived_from_run], ["run-elsewhere", "cc-s1"]);
  const window = (derivedFromRun) => sessionMemoryBody(scope, { session_id: "s1" }, TURNS, { derivedFromRun });
  assert.equal("derived_from_run" in window(""), false);
  assert.equal(window("cc-s1").derived_from_run, "cc-s1");
});

test("a memory window names the run the session's hook reads go under, by which the server finds what a correction can name", () => {
  const { tmp } = dirs();
  const opts = { tmp, client: "claude-code", env: ON };
  const window = (sid) =>
    sessionMemoryBody(scope, { session_id: sid }, TURNS, { derivedFromRun: runCitation(sid, opts).run });
  // After a /clear the primer, the recalls and the file lookups go under the cleared session's run.
  connected("s1", tmp);
  writeRunBegun("s2", "cc-s2", { tmp });
  startConnectionRun("s2", "s1", { tmp });
  assert.equal(runLabelHeaders("s2", opts)["x-loom-run-id"], "cc-s1");
  assert.deepEqual([window("s2").run_id, window("s2").derived_from_run], ["cc-s1", "cc-s1"]);
  // A window that cites no run names the session's own, as its reads do.
  assert.equal(window("s3").run_id, "cc-s3");
  assert.equal(runLabelHeaders("s3", opts)["x-loom-run-id"], "cc-s3");
});

test("the repository row declares labels: [], for it is measured in the checkout", () => {
  const held = { asked: { ...scope, memory_key: "repo:x" }, repo: "x", row: null };
  assert.deepEqual(rowPost(held, "{}", "test-cost", []).body.labels, []);
});

test("a refusal for want of a run is told by its reason and the setting it names, never by the code alone", () => {
  assert.equal(derivationRefused(PERSON_RULE), true);
  // The bot rules' refusal names no setting: a refusal of that write alone.
  assert.equal(derivationRefused(refusal("derivation_required")), false);
  assert.equal(derivationRefused(refusal("derivation_required", { setting: "other" })), false);
  assert.equal(derivationRefused(refusal("derivation_unknown")), false);
  assert.equal(derivationRefused({ status: 422, body: { detail: { code: "VALIDATION_FAILED" } } }), false);
  assert.equal(derivationRefused(refusal("rollout_incomplete", {}, "OVERLOADED", 503)), false);
  assert.equal(derivationRefused(refusal("derivation_required", { setting: "label_person_writes" }, "X", 503)), false);
  assert.equal(derivationRefused({ status: 0, body: null, code: "TIMEOUT" }), false);
  assert.equal(derivationRefused(null), false);
  assert.equal(derivationUnknown(refusal("derivation_unknown")), true);
  assert.equal(derivationUnknown(PERSON_RULE), false);
});

test("two refusals of one op in one namespace note one entry and print nothing", async () => {
  const { tmp } = dirs();
  const printed = [];
  const writes = [process.stdout.write, process.stderr.write];
  process.stdout.write = process.stderr.write = (chunk) => (printed.push(String(chunk)), true);
  const codex = { run: "", cause: "no_run_client" };
  let sent;
  let noted;
  try {
    sent = await sendCited(async () => PERSON_RULE, NOTE, { namespace: "team" }, "s1", codex, { tmp });
    noted = noteDerivationRefused("s1", NOTE, { namespace: "team" }, codex, { tmp });
  } finally {
    [process.stdout.write, process.stderr.write] = writes;
  }
  assert.deepEqual([sent.refused, noted], [true, false]);
  assert.deepEqual(printed, []);
  assert.equal(derivationRefusedIn("s1", NOTE, "team", codex, { tmp }), true);
  // Another op, namespace or session goes on.
  assert.equal(derivationRefusedIn("s1", "conversation.append", "team", codex, { tmp }), false);
  assert.equal(derivationRefusedIn("s1", NOTE, "other", codex, { tmp }), false);
  assert.equal(derivationRefusedIn("s2", NOTE, "team", codex, { tmp }), false);
  // Neither a body with no namespace nor a cause the notice has no words for is noted.
  assert.equal(noteDerivationRefused("s1", NOTE, {}, codex, { tmp }), false);
  assert.equal(noteDerivationRefused("s1", NOTE, { namespace: "team" }, { cause: "" }, { tmp }), false);
  // A refusal that names no setting is no refusal for want of a run, and nothing is noted for it.
  const bot = await sendCited(async () => refusal("derivation_required"), NOTE, { namespace: "team" }, "s3", codex, {
    tmp,
  });
  assert.equal(bot.refused, false);
  assert.equal(derivationRefusedIn("s3", NOTE, "team", codex, { tmp }), false);
});

test("a refusal while the run had not begun stands only until it has", () => {
  const { tmp } = dirs();
  connected("s1", tmp, null);
  const pending = cite("s1", tmp);
  noteDerivationRefused("s1", NOTE, { namespace: "team" }, pending, { tmp });
  assert.equal(derivationRefusedIn("s1", NOTE, "team", cite("s1", tmp), { tmp }), true);
  writeRunBegun("s1", "cc-s1", { tmp });
  assert.equal(derivationRefusedIn("s1", NOTE, "team", cite("s1", tmp), { tmp }), false);
});

test("a cited run the server has no record of is cited no more, and the write goes once without it", async () => {
  const { tmp } = dirs();
  connected("s1", tmp);
  const sent = [];
  const answers = [refusal("derivation_unknown"), PERSON_RULE, PERSON_RULE];
  const post = async (op, body) => (sent.push(body), answers.shift());
  const body = setBody(scope, "loom", "note", cite("s1", tmp).run);
  const first = await sendCited(post, NOTE, body, "s1", cite("s1", tmp), { tmp });
  assert.deepEqual(
    sent.map((b) => b.derived_from_run),
    ["cc-s1", undefined],
  );
  assert.equal(first.refused, true);
  assert.deepEqual(cite("s1", tmp), { run: "", cause: "run_unknown" });
  assert.equal(derivationRefusedIn("s1", NOTE, "coding", cite("s1", tmp), { tmp }), true);
  // A body built before the mark goes once, without the run.
  await sendCited(post, "conversation.append", body, "s1", { cause: "" }, { tmp });
  assert.deepEqual(
    sent.map((b) => b.derived_from_run),
    ["cc-s1", undefined, undefined],
  );
  // An answer that is no refusal settles nothing.
  const ok = await sendCited(async () => ({ status: 200, body: {} }), NOTE, body, "s2", { cause: "" }, { tmp });
  assert.deepEqual([ok.res.status, ok.refused, cite("s2", tmp).cause], [200, false, "connection_run"]);
});

test("a repository row's labels: [] that the bot rules refuse goes once more without it, labelled from the reads", async () => {
  const { tmp } = dirs();
  const held = { asked: { ...scope, memory_key: "repo:x" }, repo: "x", row: null };
  const { op, body } = rowPost(held, "{}", "test-cost", []);
  // A service account whose token run read another namespace: the server refuses the
  // declaration, naming that namespace and no setting.
  const outside = refusal("derivation_required", { namespaces: ["other"] });
  const sent = [];
  const answers = [outside, { status: 200, body: { stored: true } }];
  const post = async (_op, b) => (sent.push(b), answers.shift());
  const out = await sendCited(post, op, body, "s1", { cause: "" }, { tmp });
  assert.deepEqual(
    sent.map((b) => b.labels),
    [[], undefined],
  );
  assert.deepEqual([out.res.status, out.refused], [200, false]);
  assert.equal(sent[1].if_match_sha256, "absent", "the rest of the row goes unchanged");
  // Refused again without it: that answer stands, and the row goes no third time.
  const twice = [outside, outside];
  const again = await sendCited(async () => twice.shift(), op, body, "s1", { cause: "" }, { tmp });
  assert.deepEqual([again.res.status, twice.length], [422, 0]);
  // A write that declares nothing, or a refusal naming the setting, is sent once.
  let posts = 0;
  const count = (res) => async () => (posts++, res);
  await sendCited(count(outside), NOTE, { namespace: "team" }, "s2", { cause: "" }, { tmp });
  await sendCited(count(PERSON_RULE), op, body, "s2", { cause: "no_run_client" }, { tmp });
  assert.equal(posts, 2);
});

test("the notice names what was not stored, the setting and the cause, once per namespace and cause on the machine", () => {
  const { tmp, durable } = dirs();
  const where = { tmp, durable };
  const codex = { run: "", cause: "no_run_client" };
  noteDerivationRefused("s1", NOTE, { namespace: "team" }, codex, where);
  noteDerivationRefused("s1", "session.brief_save", { namespace: "team" }, codex, where);
  const told = derivationNotice("s1", { systemMessage: false, ...where });
  assert.deepEqual(Object.keys(told), ["line"]);
  assert.ok(told.line.startsWith("Tell the user once: "), told.line);
  for (const part of [
    "working-memory note and brief",
    "in team:",
    "label_person_writes",
    "Namespace settings → Governance",
  ]) {
    assert.ok(told.line.includes(part), part);
  }
  assert.equal(derivationNotice("s1", { systemMessage: false, ...where }), null, "told once");
  // A new session on this machine refused the same way hears nothing more.
  noteDerivationRefused("s2", NOTE, { namespace: "team" }, codex, where);
  assert.equal(derivationNotice("s2", { systemMessage: false, ...where }), null);
  // The same namespace of another org, or on another server, is told on its own.
  noteDerivationRefused("o1", NOTE, { org: "globex", namespace: "team" }, codex, where);
  assert.match(derivationNotice("o1", { systemMessage: false, ...where }).line, /in team:/);
  noteDerivationRefused("v1", NOTE, { namespace: "team" }, codex, { ...where, serverUrl: "https://other.example.com" });
  assert.match(derivationNotice("v1", { systemMessage: false, ...where }).line, /in team:/);
  // Another namespace, or another cause, is told on its own.
  noteDerivationRefused("s2", NOTE, { namespace: "docs" }, codex, where);
  assert.match(derivationNotice("s2", { systemMessage: false, ...where }).line, /in docs:/);
  const causes = [
    [{ cause: "ledger_off" }, /LOOM_RUN_LEDGER=off\) and restart Claude Code/],
    [{ cause: "connection_run" }, /Restart Claude Code/],
    [{ cause: "run_not_begun" }, /has not begun yet/],
    // A /clear keeps the connection and its run: only a restart opens a new one.
    [
      { cause: "run_refused", why: "HTTP 403" },
      /refused to open the session's run \(HTTP 403\)\. Restart Claude Code once that is fixed\.$/,
    ],
    [{ cause: "run_unknown" }, /no record of the session's run .*Restart Claude Code/],
  ];
  for (const [i, [noRun, words]] of causes.entries()) {
    noteDerivationRefused(`c${i}`, "conversation.append", { namespace: "team" }, noRun, where);
    const shown = derivationNotice(`c${i}`, { systemMessage: true, ...where });
    assert.deepEqual(Object.keys(shown), ["systemMessage"]);
    assert.match(shown.systemMessage, words);
    assert.match(shown.systemMessage, /chat turns in team: its label_person_writes setting/);
  }
  // A session with nothing noted has no notice.
  assert.equal(derivationNotice("s5", { systemMessage: true, ...where }), null);
});

test("a client other than Claude Code is told that it sends no run, whatever cause an unnamed writer noted", () => {
  const { tmp, durable } = dirs();
  const where = { tmp, durable };
  // The generic wiring runs its writers with no client name: they note Claude Code's causes.
  noteDerivationRefused("g1", NOTE, { namespace: "team" }, { cause: "connection_run" }, where);
  noteDerivationRefused("g1", "conversation.append", { namespace: "team" }, { cause: "run_not_begun" }, where);
  const told = derivationNotice("g1", { systemMessage: false, client: "generic", ...where });
  assert.match(told.line, /working-memory note and chat turns in team: .*this client sends none\./);
  assert.doesNotMatch(told.line, /Claude Code/);
  assert.equal(derivationNotice("g1", { systemMessage: false, client: "generic", ...where }), null, "told once");
});

test("the Stop hook sends no turns into a namespace that refused the session's turns, and moves past them", () => {
  const { tmp } = dirs();
  const transcript = path.join(tmp, "t.jsonl");
  const turns = [
    { type: "user", uuid: "u1", message: { role: "user", content: "fix the parser" } },
    { type: "assistant", uuid: "a1", message: { role: "assistant", content: [{ type: "text", text: "Fixed." }] } },
  ];
  fs.writeFileSync(transcript, turns.map((o) => JSON.stringify(o)).join("\n") + "\n");
  noteDerivationRefused(
    "s-refused",
    "conversation.append",
    { namespace: "agent-x" },
    { cause: "no_run_client" },
    { tmp },
  );
  const hook = fileURLToPath(new URL("../hooks/loom-conversation.mjs", import.meta.url));
  spawnSync(process.execPath, [hook, "Stop", "codex"], {
    input: JSON.stringify({ session_id: "s-refused", transcript_path: transcript, cwd: tmp }),
    env: hostEnv({
      PATH: process.env.PATH,
      HOME: path.dirname(tmp),
      TMPDIR: tmp,
      LOOM_BASE_URL: "http://127.0.0.1:9",
      LOOM_API_KEY: "x.y.z",
      LOOM_ORG: "acme",
      LOOM_NAMESPACE: "agent-x",
      LOOM_CONV_SETTLE_MS: "0",
    }),
    timeout: 10_000,
  });
  assert.deepEqual(
    fs.readdirSync(tmp).filter((n) => n.startsWith("loom-flush-")),
    [],
  );
  const cursor = fs.readFileSync(path.join(tmp, "loom-conv-s-refused.offset"), "utf8");
  assert.equal(cursor, String(fs.statSync(transcript).size));
});
