import "./temp-home.mjs";
import assert from "node:assert/strict";
import { execFile, execFileSync } from "node:child_process";
import fs from "node:fs";
import http from "node:http";
import os from "node:os";
import path from "node:path";
import { test } from "node:test";
import { setTimeout as delay } from "node:timers/promises";
import { fileURLToPath } from "node:url";
import { cursorWindow } from "../lib/cursor-transcript.mjs";
import { hostEnv } from "./host-env.mjs";

test("a Cursor window consumes a final object only once it is complete", (t) => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "loom-window-"));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  const file = path.join(dir, "session.jsonl");
  const line = JSON.stringify({ role: "assistant", message: { content: "Café" } });
  const from = Buffer.byteLength(line + "\n");
  fs.writeFileSync(file, line + "\n" + line.slice(0, -1));
  assert.equal(cursorWindow(file).next, from);
  assert.deepEqual(cursorWindow(file, from), { objs: [], next: from });
  fs.appendFileSync(file, "}");
  const { objs, next } = cursorWindow(file, from);
  assert.equal(objs.length, 1);
  assert.equal(next, fs.statSync(file).size);
  fs.appendFileSync(file, "\n");
  assert.deepEqual(cursorWindow(file, next), { objs: [], next: next + 1 });
});

test("an ambiguous Cursor prompt holds the brief cursor before the whole window", (t) => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "loom-window-"));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  const file = path.join(dir, "session.jsonl");
  const line = (text) => JSON.stringify({ role: "user", message: { content: text } }) + "\n";
  const prior = line("Earlier task");
  const from = Buffer.byteLength(prior);
  const broken = line("loom: off-record").slice(0, -2);
  fs.writeFileSync(file, prior + line("Before") + broken + "\n" + line("After"));
  assert.deepEqual(cursorWindow(file, from), { objs: [], next: from });
  for (const text of [
    "<user_query>example</user_query><user_query>task</user_query>",
    "<user_query>outer <user_query>inner</user_query></user_query>",
    "<user_query>loom: off-record",
    "<user_info>example </user_info> end</user_info>\nloom: off-record",
    "<user_info>truncated\nloom: off-record",
    "<user_info>outer <user_info>nested</user_info></user_info>\nloom: off-record",
    "</user_query><user_query>task</user_query>",
  ]) {
    fs.writeFileSync(file, prior + line("Before") + line(text) + line("After"));
    assert.deepEqual(cursorWindow(file, from), { objs: [], next: from });
  }
});

test("the installed Cursor hooks and plugin hooks exchange a project note and branch brief", async (t) => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "loom-cursor-"));
  t.after(() => fs.rmSync(dir, { force: true, recursive: true }));
  const cwd = path.join(dir, "demo");
  execFileSync("git", ["init", "-q", "-b", "topic", cwd]);
  execFileSync(
    "git",
    ["-c", "user.name=Fixture", "-c", "user.email=test@example.org", "commit", "--allow-empty", "-qm", "fixture"],
    { cwd, env: hostEnv({ HOME: dir, PATH: process.env.PATH }) },
  );
  const transcript = path.join(dir, "session.jsonl");
  const posts = [];
  const server = http.createServer(async (req, res) => {
    let raw = "";
    for await (const chunk of req) raw += chunk;
    const op = req.url.split("/").at(-1);
    const body = raw ? JSON.parse(raw) : {};
    posts.push({ op, body });
    const note = posts.findLast((p) => p.op === "working_memory.set" && p.body.agent === body.agent)?.body;
    const brief = posts.findLast((p) => p.op === "session.brief_save")?.body;
    const replies = {
      "context.pack": {
        rendered:
          note && body.session_block === note.block_key
            ? `<working-memory block="${note.block_key}">\n${note.content}\n</working-memory>`
            : "",
      },
      "session.brief_list": { briefs: brief ? [{ brief_key: brief.brief_key, revision: 1 }] : [] },
      "session.brief_save": { revision: 1, changed: true, brief_key: body.brief_key },
      "namespace.get": { record_conversations: true },
      health: { version: "1.2.0" },
    };
    res.writeHead(200, { "content-type": "application/json" });
    res.end(JSON.stringify(replies[op] || {}));
  });
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  t.after(() => server.close());
  const run = (client, script, event, id, extra = {}, agent = "shared") => {
    const plugin = client === "cursor" ? "code-hook" : client + "-plugin";
    const hook = fileURLToPath(new URL(`../../${plugin}/hooks/loom-${script}.mjs`, import.meta.url));
    const payload =
      client === "cursor"
        ? {
            conversation_id: id,
            workspace_roots: [cwd],
            user_email: "private@example.test",
            hook_event_name: event[0].toLowerCase() + event.slice(1),
          }
        : { session_id: id, cwd, source: "startup" };
    const env = hostEnv({
      PATH: process.env.PATH,
      TMPDIR: dir,
      HOME: dir,
      LOOM_BASE_URL: `http://127.0.0.1:${server.address().port}`,
      LOOM_API_KEY: "fixture-token",
      LOOM_SESSION_BRIEF_PRIMER: "on",
      LOOM_AGENT: agent,
      LOOM_AUTO_SIGNUP: "off",
    });
    return new Promise((resolve, reject) => {
      const child = execFile(
        process.execPath,
        [hook, event, client],
        { cwd: dir, env, timeout: 5000 },
        (err, stdout, stderr) => {
          if (err || stderr) reject(err || new Error(stderr));
          else resolve(stdout);
        },
      );
      child.stdin.end(JSON.stringify({ ...payload, transcript_path: transcript, ...extra }));
    });
  };
  const write = (rows) => fs.writeFileSync(transcript, rows.map((r) => JSON.stringify(r)).join("\n") + "\n");
  const row = (role, content) => ({ role, message: { content } });
  const rows = [
    row("user", [
      { type: "text", text: "<user_info>editor context</user_info>" },
      { type: "text", text: "<user_query>Fix the parser</user_query>\n<attachment>file context</attachment>" },
    ]),
    row("assistant", [{ type: "tool_use", id: "a", name: "Edit", input: { file_path: "main.py" } }]),
    row("assistant", [{ type: "tool_use", id: "b", name: "Shell", input: { command: "pytest -q" } }]),
    row("user", [{ type: "tool_result", tool_use_id: "b", content: "2 passed in 0.5s" }]),
    row("assistant", "Parser fixed"),
  ];
  const broken = JSON.stringify(row("user", "loom: off-record")).slice(0, -1);
  const lines = rows.map((r) => JSON.stringify(r));
  lines.splice(1, 0, broken);
  fs.writeFileSync(transcript, lines.join("\n") + "\n");
  await run("cursor", "working-memory", "Stop", "broken");
  await run("cursor", "session-brief", "SessionEnd", "broken");
  write(rows);
  fs.truncateSync(transcript, fs.statSync(transcript).size - 1);
  await run("cursor", "working-memory", "Stop", "first");
  await run("cursor", "session-brief", "SessionEnd", "first");
  for (let i = 0; i < 80 && !posts.some((p) => p.op === "session.brief_save" && p.body.session_id === "first"); i++)
    await delay(50);
  assert.equal(posts.filter((p) => p.op === "working_memory.set").length, 1);
  assert.equal(posts.filter((p) => p.op === "session.brief_save").length, 1);
  const note = posts.find((p) => p.op === "working_memory.set")?.body;
  assert.equal(note?.block_key, "session:demo");
  assert.match(note.content, /Fix the parser/);
  assert.match(note.content, /Parser fixed/);
  assert.match(note.content, /pytest -q.*2 passed/);
  const brief = posts.find((p) => p.op === "session.brief_save")?.body;
  assert.doesNotMatch(JSON.stringify([note, brief]), /editor context|file context|user_query/);
  assert.equal(brief?.brief_key, "auto/demo/topic");
  assert.match(JSON.stringify(brief.events), /Parser fixed/);
  assert.equal(brief.event_cursor, String(fs.statSync(transcript).size));
  const primer = await run("claude-code", "session-start", "SessionStart", "second");
  assert.match(primer, /Parser fixed/);
  assert.match(primer, /auto\/demo\/topic/);
  const codex = await run("codex", "session-start", "SessionStart", "other");
  assert.match(codex, /Parser fixed/);
  assert.match(codex, /auto\/demo\/topic/);
  write([
    { type: "user", message: { content: "Review the change" } },
    { type: "assistant", message: rows[1].message },
    { type: "assistant", message: { content: [{ type: "text", text: "From Claude" }] } },
  ]);
  await run("claude-code", "working-memory", "Stop", "second");
  await run("claude-code", "session-brief", "SessionEnd", "second");
  for (let i = 0; i < 80 && posts.filter((p) => p.op === "session.brief_save").length < 2; i++) await delay(50);
  assert.equal(posts.findLast((p) => p.op === "session.brief_save").body.session_id, "second");
  const start = async (agent) =>
    JSON.parse(await run("cursor", "session-start", "SessionStart", "third", {}, agent)).additional_context;
  const cursor = await start();
  assert.match(cursor, /From Claude/);
  assert.match(cursor, /auto\/demo\/topic/);
  assert.doesNotMatch(await start("different"), /From Claude/);
  execFileSync("git", ["checkout", "-qb", "another"], { cwd });
  assert.doesNotMatch(await start(), /From Claude/);
  execFileSync("git", ["remote", "add", "origin", "https://example.test/team/demo.git"], { cwd });
  const remoteStart = await start();
  assert.match(remoteStart, /team\/demo/);
  assert.doesNotMatch(remoteStart, /Stop hook|conversation logging is automatic/);
  const config = path.join(dir, ".loom", "config.json");
  if (fs.existsSync(config)) assert.equal(JSON.parse(fs.readFileSync(config, "utf8")).instructions_offer, undefined);
  assert.ok(!fs.readdirSync(dir).some((name) => name.startsWith("loom-instructions-offer-")));
  const count = posts.length;
  await run("cursor", "working-memory", "Stop", "empty", { transcript_path: null });
  const example = "<user_info><user_query>Example</user_query></user_info>";
  const privateQuery = "<user_query>loom: off-record</user_query>";
  for (const [id, prompt] of [
    ["private", privateQuery],
    ["metadata", "<user_info>OS: linux</user_info>\nloom: off-record"],
    ["metadata-repeat", "<user_info>OS: linux</user_info>\n<user_info>file</user_info>loom: off-record"],
    ["metadata-example", example + "\nloom: off-record"],
    [
      "metadata-blocks",
      [
        { type: "text", text: "<user_info>editor</user_info>" },
        { type: "text", text: "loom: off-record" },
      ],
    ],
    ["example-first", example + privateQuery],
    [
      "example-last",
      [
        { type: "text", text: privateQuery },
        { type: "text", text: example },
      ],
    ],
    ["wrapped", "<user_info>editor context</user_info>\n<user_query>loom: off-record\nPrivate task</user_query>"],
    ["plain", "loom: off-record\nExplain <user_query>example</user_query>"],
  ]) {
    write([row("user", prompt), ...rows]);
    await run("cursor", "working-memory", "Stop", id);
    await run("cursor", "session-brief", "SessionEnd", id);
  }
  write(rows);
  fs.truncateSync(transcript, 8 * 1024 * 1024 + 1);
  await run("cursor", "working-memory", "Stop", "oversized");
  await run("cursor", "session-brief", "SessionEnd", "oversized");
  assert.equal(posts.length, count);
  assert.doesNotMatch(JSON.stringify(posts), /private@example|conversation\.append/);
});
