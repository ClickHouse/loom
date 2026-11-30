import "./temp-home.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import { execFileSync, spawn } from "node:child_process";
import fs from "node:fs";
import http from "node:http";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";
import {
  changeCommit,
  changedDefinitions,
  changedFiles,
  sessionMemoryBody,
  sessionToolEchoes,
  structuredPieces,
  transcriptTurns,
} from "../lib/session-memory.mjs";
import { journalTurns, parseJournal } from "../lib/turn-journal.mjs";
import { hostEnv } from "./host-env.mjs";

const scope = { org: "o", namespace: "coding", agent: "claude-code", project: "loom", tags: ["project:loom"] };
const objs = [
  { type: "user", timestamp: "2026-09-12T10:00:00Z", message: { content: "<command-name>/goal</command-name>" } },
  { type: "user", timestamp: "2026-09-12T10:00:01Z", message: { content: "Fix the flaky test in ingest." } },
  { type: "assistant", message: { content: [{ type: "tool_use", name: "Read" }] } },
  { type: "assistant", isSidechain: true, message: { content: [{ type: "text", text: "side" }] } },
  { type: "user", message: { content: [{ type: "tool_result", content: "…" }] } },
  {
    type: "assistant",
    timestamp: "2026-09-12T10:05:00Z",
    message: {
      content: [
        { type: "text", text: "The test raced the queue; " },
        { type: "text", text: "pinned the order." },
      ],
    },
  },
];

test("transcriptTurns keeps real prompts and replies only", () => {
  const t = transcriptTurns(objs);
  assert.deepEqual(
    t.map((x) => x.role),
    ["user", "assistant"],
  );
  assert.equal(t[0].content, "Fix the flaky test in ingest.");
  assert.equal(t[1].content, "The test raced the queue;\npinned the order.");
  assert.equal(t[1].timestamp, "2026-09-12T10:05:00Z");
});

test("transcriptTurns leaves out a hook's feedback and keeps a slash command's body", () => {
  // A hook's feedback is stored as a user row marked isMeta: the user did not say it.
  const turns = transcriptTurns([
    ...objs,
    {
      type: "user",
      isMeta: true,
      timestamp: "2026-09-12T10:05:01Z",
      message: { content: "Stop hook feedback:\nrun: pytest tests/test_ingest.py" },
    },
    { type: "assistant", message: { content: [{ type: "text", text: "Ran it: 4 passed." }] } },
  ]);
  assert.deepEqual(
    turns.map((x) => x.role),
    ["user", "assistant", "assistant"],
  );
  assert.ok(!turns.some((x) => x.content.includes("Stop hook feedback")));
  // A session driven by a slash command alone: the row that names the command starts
  // with "<" and is no turn, and its body, also marked isMeta, is the only prompt.
  const command = transcriptTurns([
    {
      type: "user",
      message: { content: "<command-message>fix-header</command-message>\n<command-name>/fix-header</command-name>" },
    },
    {
      type: "user",
      isMeta: true,
      message: { content: [{ type: "text", text: "Fix the empty-header crash. Never mock the database." }] },
    },
    { type: "assistant", message: { content: [{ type: "text", text: "Fixed in parse_header." }] } },
  ]);
  assert.deepEqual(
    command.map((x) => [x.role, x.content]),
    [
      ["user", "Fix the empty-header crash. Never mock the database."],
      ["assistant", "Fixed in parse_header."],
    ],
  );
});

test("sessionMemoryBody is a deferred set_from_messages for the session", () => {
  const b = sessionMemoryBody(scope, { session_id: "s1", cwd: "/repo" }, transcriptTurns(objs), {
    now: "2026-09-12T11:00:00Z",
  });
  assert.equal(b.org, "o");
  assert.equal(b.session_id, "s1");
  assert.equal(b.run_id, "cc-s1");
  assert.equal(b.defer, true);
  assert.equal(b.observation_date, "2026-09-12");
  assert.deepEqual(b.extra_tags, ["source:claude-code", "project:loom"]);
  assert.equal(b.messages.length, 2);
  assert.equal(b.messages[0].timestamp, "2026-09-12T10:00:01Z");
});

test("too little to remember is null; the tail is kept under the bound", () => {
  assert.equal(sessionMemoryBody(scope, { session_id: "s1" }, [{ role: "user", content: "hi" }]), null);
  assert.equal(
    sessionMemoryBody(scope, { session_id: "s1" }, [
      { role: "assistant", content: "a" },
      { role: "assistant", content: "b" },
    ]),
    null,
  );
  assert.equal(sessionMemoryBody(scope, {}, transcriptTurns(objs)), null);
  const turns = [];
  for (let i = 0; i < 300; i++)
    turns.push({ role: i % 2 ? "assistant" : "user", content: `turn ${i} ` + "x".repeat(900) });
  const b = sessionMemoryBody(scope, { session_id: "s1" }, turns, { maxTotalChars: 20000 });
  assert.ok(b.messages.length < 200);
  assert.ok(b.messages[b.messages.length - 1].content.startsWith("turn 299"));
  assert.ok(b.messages.reduce((n, m) => n + m.content.length, 0) <= 20000);
  const long = sessionMemoryBody(scope, { session_id: "s1" }, [
    { role: "user", content: "y".repeat(10000) },
    { role: "assistant", content: "ok" },
  ]);
  assert.ok(long.messages[0].content.length <= 6000 && long.messages[0].content.endsWith("[truncated]"));
});

test("a session with under 40 bytes of user and assistant text is not sent", () => {
  const body = (user, reply, ...more) =>
    sessionMemoryBody(scope, { session_id: "s1" }, [
      { role: "user", content: user },
      { role: "assistant", content: reply },
      ...more,
    ]);
  assert.equal(body("Reply with the single word ok.", "ok"), null);
  assert.equal(body("x".repeat(38), "y"), null);
  assert.equal(body("x".repeat(39), "y").messages.length, 2);
  assert.equal(body("Use pnpm here, never npm.", "Understood: pnpm for installs.").messages.length, 2);
  // 38 characters, 100 bytes.
  assert.equal(body("今後このリポジトリではnpmではなくpnpmを使ってください。", "了解しました。").messages.length, 2);
  // An image placeholder is not text the user or the assistant wrote, whether a
  // tool's turn or a pasted image's line. A body that is sent keeps it.
  assert.equal(
    body("what is this?", "A red bar.", { role: "tool", content: "[image: 1 image result returned by a tool]" }),
    null,
  );
  assert.equal(body("ok?\n[image: image/png]\n[image: image/png https://example.com/a.png]", "ok"), null);
  assert.equal(body("ok?\n[image: image/png http://[::1]/a.png]", "ok"), null);
  assert.equal(body("x".repeat(37) + "\n[image: image/png]", "y"), null);
  assert.ok(body("x".repeat(39) + "\n[image: image/png]", "y").messages[0].content.endsWith("[image: image/png]"));
});

test("transcriptTurns keeps the pointer to a pasted image and to an image a tool returned", () => {
  const png = { type: "image", source: { type: "base64", media_type: "image/png", data: "AAAA" } };
  const turns = transcriptTurns([
    { type: "user", timestamp: "t1", message: { content: [{ type: "text", text: "why is this red?" }, png] } },
    { type: "assistant", message: { content: [{ type: "tool_use", name: "Read" }] } },
    {
      type: "user",
      timestamp: "t2",
      message: { content: [{ type: "tool_result", tool_use_id: "x", content: [png] }] },
    },
    { type: "user", message: { content: [{ type: "tool_result", content: "plain text result" }] } },
    {
      type: "assistant",
      timestamp: "t3",
      message: { content: [{ type: "text", text: "The bar is a failing check." }] },
    },
  ]);
  assert.deepEqual(turns, [
    { role: "user", content: "why is this red?\n[image: image/png]", timestamp: "t1" },
    { role: "tool", content: "[image: 1 image result returned by a tool]", timestamp: "t2" },
    { role: "assistant", content: "The bar is a failing check.", timestamp: "t3" },
  ]);
  assert.ok(!JSON.stringify(turns).includes("AAAA"));
});

test("the session-memory body carries the keys the session recalled, deduped and capped", () => {
  const scope = { org: "o", namespace: "jdoe-ns", agent: "claude-code", tags: [] };
  const turns = [
    { role: "user", content: "what is my coffee type?", timestamp: "2026-09-20T08:00:00Z" },
    { role: "assistant", content: "Espresso, as you told me.", timestamp: "2026-09-20T08:00:05Z" },
    { role: "user", content: "thanks", timestamp: "2026-09-20T08:00:09Z" },
  ];
  const b = sessionMemoryBody(scope, { session_id: "s1" }, turns, {
    recalledKeys: ["coffee_type", "coffee_type", "", "where_i_live"],
  });
  assert.deepEqual(b.recalled_keys, ["coffee_type", "where_i_live"]);
  const none = sessionMemoryBody(scope, { session_id: "s1" }, turns);
  assert.equal(none.recalled_keys, undefined, "nothing recalled: no field");
});

// What the session's own Loom tool calls carried rides to the
// extractor, so a fact restating it is dropped as an echo.
const loomSession = [
  { type: "user", message: { content: "save my merge preference" } },
  {
    type: "assistant",
    message: {
      content: [
        {
          type: "tool_use",
          id: "t1",
          name: "mcp__loom__loom_memory_set",
          input: { memory_key: "test/loomcheck/pref", value: "I prefer squash merges for small PRs" },
        },
      ],
    },
  },
  {
    type: "user",
    message: {
      content: [
        { type: "tool_result", tool_use_id: "t1", content: '{"memory_key":"test/loomcheck/pref","version":"1"}' },
      ],
    },
  },
  {
    type: "assistant",
    message: {
      content: [
        {
          type: "tool_use",
          id: "t2",
          name: "mcp__plugin_loom_loom__loom_search",
          input: { query: "what merge style do I prefer?" },
        },
        { type: "tool_use", id: "t3", name: "Bash", input: { command: "ls -la /some/where/long" } },
      ],
    },
  },
  {
    type: "user",
    message: {
      content: [
        {
          type: "tool_result",
          tool_use_id: "t2",
          content:
            '{"memory":{"results":[{"memory_key":"user_merge","content_excerpt":"User prefers rebase merges"},{"memory_key":"chunk:9:1"}]}}',
        },
        { type: "tool_result", tool_use_id: "t3", content: "total 0 drwxr-xr-x files" },
      ],
    },
  },
  { type: "attachment", attachment: { type: "hook_success", content: "# Loom memory primer — project: hooktest" } },
  { type: "assistant", message: { content: [{ type: "text", text: "Saved. You prefer squash merges." }] } },
];

test("sessionToolEchoes: loom tool args and results ride, asks and other tools do not", () => {
  const e = sessionToolEchoes(loomSession);
  assert.ok(e.values.includes("I prefer squash merges for small PRs"), "the written value");
  assert.ok(
    e.values.some((v) => v.includes("User prefers rebase merges")),
    "the search result",
  );
  assert.ok(!e.values.includes("what merge style do I prefer?"), "a query is the user's own words, not an echo");
  assert.ok(
    !e.values.some((v) => v.includes("drwxr-xr-x") || v.includes("/some/where")),
    "a non-loom tool is not an echo",
  );
  assert.deepEqual(e.keys.sort(), ["test/loomcheck/pref", "user_merge"], "keys named or served; chunks excluded");
});

test("sessionToolEchoes reads a Codex rollout's McpToolCall items", () => {
  const rollout = [
    { type: "session_meta", payload: { id: "01a0" } },
    {
      type: "event_msg",
      payload: {
        type: "item_completed",
        item: {
          type: "McpToolCall",
          server: "loom",
          tool: "loom_memory_set",
          arguments: { memory_key: "test/loomcheck-cx/pref", value: "I prefer squash merges for small PRs" },
          result: {
            content: [
              { type: "text", text: '{"memory_key": "test/loomcheck-cx/pref", "version": "1790324409380744712"}' },
            ],
          },
        },
      },
    },
    {
      type: "event_msg",
      payload: {
        type: "item_completed",
        item: {
          type: "McpToolCall",
          server: "loom",
          tool: "loom_inbox_list",
          arguments: { mine_everywhere: true },
          result:
            "{'content': [{'type': 'text', 'text': '{\"inboxes\": [{\"inbox\": \"loomcheck\", \"owner_namespace\": \"jdoe-ns\"}]}'}]}",
        },
      },
    },
    {
      type: "event_msg",
      payload: {
        type: "item_completed",
        item: {
          type: "McpToolCall",
          server: "github",
          tool: "search_issues",
          arguments: { q: "drwxr-xr-x something long" },
          result: "nothing here at all",
        },
      },
    },
    {
      type: "event_msg",
      payload: { type: "item_completed", item: { type: "CommandExecution", command: "ls -la /some/where" } },
    },
  ];
  const e = sessionToolEchoes(rollout);
  assert.ok(e.values.includes("I prefer squash merges for small PRs"), "the written value");
  assert.ok(
    e.values.some((v) => v.includes('"version": "1790324409380744712"')),
    "the structured result",
  );
  assert.ok(
    e.values.some((v) => v.includes("owner_namespace")),
    "a result stored as a string",
  );
  assert.ok(
    !e.values.some((v) => v.includes("drwxr-xr-x") || v.includes("nothing here")),
    "another server is not an echo",
  );
  assert.deepEqual(e.keys, ["test/loomcheck-cx/pref"]);
});

test("the primer attachment never becomes a turn the extractor reads", () => {
  const turns = transcriptTurns(loomSession);
  assert.ok(turns.every((t) => !t.content.includes("Loom memory primer")));
  assert.deepEqual(
    turns.map((t) => t.role),
    ["user", "assistant"],
  );
});

test("the session-memory body carries session_values and merges the echoed keys into recalled_keys", () => {
  const scope = { org: "o", namespace: "n", agent: "claude-code", tags: [] };
  const turns = transcriptTurns(loomSession);
  const b = sessionMemoryBody(scope, { session_id: "s1" }, turns, {
    recalledKeys: ["k0"],
    echoes: sessionToolEchoes(loomSession),
  });
  assert.ok(b.session_values.includes("I prefer squash merges for small PRs"));
  assert.deepEqual(b.recalled_keys.sort(), ["k0", "test/loomcheck/pref", "user_merge"]);
  const none = sessionMemoryBody(scope, { session_id: "s1" }, turns, {});
  assert.equal(none.session_values, undefined);
});

test("sessionToolEchoes is bounded", () => {
  const big = [];
  for (let i = 0; i < 200; i += 1) {
    big.push({
      type: "assistant",
      message: {
        content: [
          {
            type: "tool_use",
            id: `x${i}`,
            name: "mcp__loom__loom_memory_set",
            input: { memory_key: `k${i}`, value: `value number ${i} `.repeat(800) },
          },
        ],
      },
    });
  }
  const e = sessionToolEchoes(big);
  assert.ok(e.values.length <= 80 && e.values.join("").length <= 80000 && e.values.every((v) => v.length <= 8000));
  assert.ok(e.keys.length <= 200);
});

// A Codex result whose text is a pointer to a stored result is read
// from structuredContent, split into parseable rows when it is large.
test("sessionToolEchoes: a Codex pointer result is read from structuredContent", () => {
  const item = (result) => ({
    type: "event_msg",
    payload: {
      type: "item_completed",
      item: {
        type: "McpToolCall",
        server: "loom",
        tool: "loom_code_search",
        arguments: { query: "dup check" },
        result,
      },
    },
  });
  const small = sessionToolEchoes([
    item({
      content: [{ type: "text", text: "Result in structuredContent." }],
      structuredContent: {
        results: [{ path: "server/handlers/tracker_dupcheck.py", body: "The legs are tracker.similar's" }],
      },
    }),
  ]);
  assert.ok(!small.values.includes("Result in structuredContent."));
  assert.ok(small.values.some((v) => v.includes("tracker_dupcheck.py") && JSON.parse(v)));
  const rows = Array.from({ length: 40 }, (_, i) => ({ path: `f${i}.py`, body: "x".repeat(400) }));
  const big = sessionToolEchoes([
    item({
      content: [{ type: "text", text: "Result in structuredContent." }],
      structuredContent: { results: rows, abstain: false },
    }),
  ]);
  assert.ok(big.values.length >= 40 && big.values.every((v) => JSON.parse(v)));
});

test("structuredPieces: whole when it fits, one piece per row when not", () => {
  assert.deepEqual(structuredPieces(null), []);
  assert.equal(structuredPieces({ a: 1 }).length, 1);
  const big = structuredPieces({ rows: Array.from({ length: 30 }, () => "y".repeat(500)), n: 30 });
  assert.equal(big.length, 31);
});

// A synthetic GitHub token: redactSecrets matches its shape.
const GH_TOKEN = "ghp_" + "A1b2C3d4E5".repeat(3) + "F6g7H8";
const GH_TAIL = GH_TOKEN.slice(4, 24); // what a clipped token would still leak

test("SessionEnd body from a transcript carries no captured secret", () => {
  const transcript = [
    { type: "user", message: { content: `deploy with ${GH_TOKEN} please` } },
    {
      type: "assistant",
      message: {
        content: [
          { type: "text", text: `Using ${GH_TOKEN} now.` },
          { type: "tool_use", id: "t1", name: "mcp__loom__loom_memory_set", input: { value: `ci token ${GH_TOKEN}` } },
        ],
      },
    },
    { type: "user", message: { content: [{ type: "tool_result", tool_use_id: "t1", content: `stored ${GH_TOKEN}` }] } },
  ];
  const echoes = sessionToolEchoes(transcript);
  assert.ok(echoes.values.length >= 2);
  const body = sessionMemoryBody(scope, { session_id: "s1" }, transcriptTurns(transcript), { echoes });
  const wire = JSON.stringify(body);
  assert.ok(!wire.includes(GH_TAIL), wire);
  assert.ok(wire.includes("[redacted]"));
});

test("SessionEnd body from the journal carries no captured secret, even at the clip edge", () => {
  const pad = "x".repeat(40);
  const rows = parseJournal(
    [
      JSON.stringify({ role: "user", content: `${pad} ${GH_TOKEN}`, at: "2026-09-12T10:00:00Z" }),
      JSON.stringify({ role: "assistant", content: `ok, ${GH_TOKEN}`, at: "2026-09-12T10:00:01Z" }),
    ].join("\n"),
  );
  // The clip falls inside the first turn's token: redacting after it would leak the tail.
  const body = sessionMemoryBody(scope, { session_id: "s1" }, journalTurns(rows), { maxMessageChars: 80 });
  const wire = JSON.stringify(body);
  assert.ok(!wire.includes(GH_TAIL), wire);
  assert.equal(body.messages.length, 2);
});

// --- the checkout's changed files, for the session's fix record ---------------

function checkout() {
  const dir = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "loom-changed-")));
  const g = (...a) =>
    execFileSync("git", ["-c", "user.email=t@t", "-c", "user.name=t", ...a], {
      cwd: dir,
      env: { ...process.env, GIT_COMMITTER_DATE: "2026-01-01T00:00:00Z", GIT_AUTHOR_DATE: "2026-01-01T00:00:00Z" },
    });
  g("init", "-q");
  for (const f of ["src/a.py", "src/b.py", "tests/test_a.py", "notes.txt"]) {
    fs.mkdirSync(path.join(dir, path.dirname(f)), { recursive: true });
    fs.writeFileSync(path.join(dir, f), "one\n");
  }
  fs.writeFileSync(path.join(dir, ".gitignore"), "build/\n");
  g("add", "-A");
  g("commit", "-q", "-m", "base");
  // Every file was last written an hour before the session began.
  const before = new Date(Date.now() - 3600_000);
  for (const f of ["src/a.py", "src/b.py", "tests/test_a.py", "notes.txt"])
    fs.utimesSync(path.join(dir, f), before, before);
  return { dir, g };
}

test("changedFiles: what differs from the checkout's state when the session began, whatever wrote it", () => {
  const { dir } = checkout();
  const since = Date.now() - 60_000;
  // Nothing changed yet: an empty list, which is not "unknown".
  assert.deepEqual(changedFiles(dir, since), []);
  // A file left dirty before the session is not the session's.
  fs.writeFileSync(path.join(dir, "notes.txt"), "parked\n");
  const old = new Date(since - 600_000);
  fs.utimesSync(path.join(dir, "notes.txt"), old, old);
  // The session: a tracked file through the shell, a new file, one it committed,
  // a build output git ignores, and a test file it changed and put back.
  fs.writeFileSync(path.join(dir, "src/a.py"), "two\n");
  fs.writeFileSync(path.join(dir, "src/new.py"), "new\n");
  fs.mkdirSync(path.join(dir, "build"));
  fs.writeFileSync(path.join(dir, "build/out.o"), "x");
  fs.writeFileSync(path.join(dir, "src/b.py"), "two\n");
  execFileSync("git", ["-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "-m", "fix b", "src/b.py"], {
    cwd: dir,
  });
  fs.writeFileSync(path.join(dir, "tests/test_a.py"), "temporary\n");
  fs.writeFileSync(path.join(dir, "tests/test_a.py"), "one\n");
  const changed = changedFiles(dir, since, [path.join(dir, "src/a.py"), "tests/test_a.py"]);
  assert.deepEqual(changed.map((c) => c.path).sort(), ["src/a.py", "src/b.py", "src/new.py"]);
  for (const c of changed) {
    assert.equal(c.modified_at, new Date(fs.statSync(path.join(dir, c.path)).mtimeMs).toISOString());
    assert.deepEqual(Object.keys(c), ["path", "modified_at"]);
  }
  // From a folder of the checkout, the paths are still the checkout's.
  assert.deepEqual(
    changedFiles(path.join(dir, "src"), since)
      .map((c) => c.path)
      .sort(),
    ["src/a.py", "src/b.py", "src/new.py"],
  );
});

test("changedDefinitions: the definition above each hunk and the ones a hunk adds", () => {
  const diff = [
    "diff --git a/http/parse.py b/http/parse.py",
    "--- a/http/parse.py",
    "+++ b/http/parse.py",
    "@@ -1 +1 @@",
    "-import re",
    "+import re, os",
    "@@ -12 +12,2 @@ class Parser(Base):",
    "-        return None",
    "+        return ()",
    "+        # ++ b/not/a/header.py",
    "@@ -40,0 +42,3 @@ def parse_header(line):",
    "+async def parse_all(lines):",
    "+    return [parse_header(x) for x in lines]",
    "+",
    "@@ -60 +64 @@ __all__ = [",
    '-    "parse_header",',
    '+    "parse_header", "parse_all",',
    "@@ -70,2 +73,0 @@ def parse_all(lines):",
    "-def gone():",
    "-    pass",
    "@@ -80 +81 @@ def kept():",
    "-def old_name(line):",
    "+def new_name(line):",
    "diff --git a/srv/handler.go b/srv/handler.go",
    "--- a/srv/handler.go",
    "+++ b/srv/handler.go",
    "@@ -8 +8 @@ func (s *Server) Handle(w http.ResponseWriter, r *http.Request) {",
    "-\treturn nil",
    "+\treturn err",
    "diff --git a/old.py b/old.py",
    "--- a/old.py",
    "+++ /dev/null",
    "@@ -1,2 +0,0 @@",
    "-def gone():",
    "-    pass",
    "diff --git a/README.md b/README.md",
    "--- a/README.md",
    "+++ b/README.md",
    "@@ -3 +3,2 @@ type error: the value is null",
    "-function call(",
    "+function call(args,",
    "+class Parser:",
    "",
  ].join("\n");
  assert.deepEqual(Object.fromEntries(changedDefinitions(diff)), {
    // The hunk that adds `parse_all` is not inside `parse_header`, the one above it.
    // A definition the change removed is not named, and neither is the one above it.
    // A line of a document that reads like a definition names nothing.
    "http/parse.py": ["Parser", "parse_all", "new_name"],
    "srv/handler.go": ["Handle"],
  });
  for (const [line, name] of [
    ["export default class Session extends Base {", "Session"],
    ["pub(crate) async fn load_rows(conn: &Conn) -> Rows {", "load_rows"],
    ["  def self.build(attrs)", "build"],
    ["    public static function fromArray(array $a): self", "fromArray"],
    ["type Row struct {", "Row"],
    ["class Session", "Session"],
    ["from .models import (", undefined],
    ["static int parse(const char *s)", undefined],
    // Prose that starts with a keyword is no definition.
    ["class of 2020 students", undefined],
    ["type checking is slow here", undefined],
  ]) {
    assert.deepEqual(changedDefinitions(`+++ b/f.py\n@@ -1 +1 @@ ${line}\n-a\n+b\n`).get("f.py")[0], name, line);
  }
  // Not a file of code: a document, configuration, a file without an extension.
  for (const file of ["README.md", "ci/build.yaml", "CHANGELOG", "constructor"]) {
    assert.equal(changedDefinitions(`+++ b/${file}\n@@ -1 +1 @@ def parse(line):\n-a\n+b\n`).size, 0, file);
  }
  assert.equal(changedDefinitions("").size, 0);
});

test("changedFiles: a tracked file names the definitions its changed lines are in", () => {
  const { dir, g } = checkout();
  const body = (ret) => `import os\n\n\nclass Parser:\n    def parse(self, line):\n        return ${ret}\n`;
  fs.writeFileSync(path.join(dir, "src/a.py"), body("None"));
  fs.writeFileSync(path.join(dir, "constructor"), "one\n");
  g("add", "constructor");
  g("commit", "-q", "-am", "a parser");
  const since = Date.now() - 60_000;
  const old = new Date(since - 600_000);
  fs.utimesSync(path.join(dir, "src/a.py"), old, old);
  fs.writeFileSync(path.join(dir, "src/a.py"), body("()"));
  fs.writeFileSync(path.join(dir, "src/new.py"), "def fresh():\n    pass\n");
  // A file named as a property every object has is listed like any other.
  fs.writeFileSync(path.join(dir, "constructor"), "two\n");
  fs.writeFileSync(path.join(dir, "toString"), "one\n");
  const changed = () => changedFiles(dir, since).map((c) => [c.path, c.definitions]);
  // git names the line above the change that starts in the first column: the class.
  // An untracked file has no diff, so it names none.
  const named = [
    ["constructor", undefined],
    ["src/a.py", ["Parser"]],
    ["src/new.py", undefined],
    ["toString", undefined],
  ];
  assert.deepEqual(changed(), named);
  // The user's diff prefixes do not change what is read.
  g("config", "diff.noprefix", "true");
  assert.deepEqual(changed(), named);
  g("config", "diff.noprefix", "false");
  g("config", "diff.mnemonicPrefix", "true");
  assert.deepEqual(changed(), named);
});

test("changedFiles: the user's diff settings do not change the definitions named", () => {
  const { dir, g } = checkout();
  const body = (a, b) => `def alpha():\n    return ${a}\n\n\ndef beta():\n    return ${b}\n`;
  fs.writeFileSync(path.join(dir, "src/a.py"), body(1, 2));
  g("commit", "-q", "-am", "two functions");
  const since = Date.now() - 60_000;
  const old = new Date(since - 600_000);
  fs.utimesSync(path.join(dir, "src/a.py"), old, old);
  fs.writeFileSync(path.join(dir, "src/a.py"), body(10, 20));
  const named = () => changedFiles(dir, since).map((c) => [c.path, c.definitions]);
  assert.deepEqual(named(), [["src/a.py", ["alpha", "beta"]]]);
  // Hunks that the setting would join are read apart: the second names its own function.
  g("config", "diff.interHunkContext", "10");
  assert.deepEqual(named(), [["src/a.py", ["alpha", "beta"]]]);
  // A textconv program is not run: what it prints is not the file.
  g("config", "diff.interHunkContext", "0");
  fs.writeFileSync(path.join(dir, ".gitattributes"), "*.py diff=shown\n");
  g("config", "diff.shown.textconv", "echo def shown:;:");
  assert.deepEqual(
    named().filter(([file]) => file !== ".gitattributes"),
    [["src/a.py", ["alpha", "beta"]]],
  );
});

test("changedFiles: null when the session's change is not known from the checkout", () => {
  const { dir, g } = checkout();
  const since = Date.now() - 60_000;
  fs.writeFileSync(path.join(dir, "src/a.py"), "two\n");
  // No start time, and a folder that is no checkout.
  assert.equal(changedFiles(dir, 0), null);
  assert.equal(changedFiles(fs.realpathSync(os.tmpdir()), since), null);
  // The session's edit tool wrote outside the checkout: the list would leave that out.
  assert.equal(changedFiles(dir, since, [path.join(os.tmpdir(), "elsewhere.py")]), null);
  // The session began before the checkout's first commit: no starting state.
  assert.equal(changedFiles(dir, Date.parse("2025-06-01T00:00:00Z")), null);
  // A file the session deleted has no time.
  fs.rmSync(path.join(dir, "src/b.py"));
  assert.equal(changedFiles(dir, since), null);
  g("checkout", "-q", "--", "src/b.py");
  fs.utimesSync(path.join(dir, "src/b.py"), new Date(since - 1000), new Date(since - 1000));
  assert.deepEqual(
    changedFiles(dir, since).map((c) => c.path),
    ["src/a.py"],
  );
  // The session's edit tool wrote a file git ignores, which no list names.
  fs.mkdirSync(path.join(dir, "build"));
  fs.writeFileSync(path.join(dir, "build/gen.py"), "x");
  assert.equal(changedFiles(dir, since, ["src/a.py", "build/gen.py"]), null);
  // A scratch file it wrote and removed left nothing to name.
  assert.deepEqual(
    changedFiles(dir, since, ["src/a.py", "repro.py"]).map((c) => c.path),
    ["src/a.py"],
  );
  // Another repository inside the checkout: git names its folder, not its files.
  const nested = path.join(dir, "vendor/lib");
  fs.mkdirSync(nested, { recursive: true });
  fs.writeFileSync(path.join(nested, "x.py"), "x");
  for (const args of [
    ["init", "-q"],
    ["add", "-A"],
    ["-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "-m", "x"],
  ])
    execFileSync("git", args, { cwd: nested });
  // Left as it was before the session, its folder is passed over; a file in it the edit tool wrote is not.
  fs.utimesSync(nested, new Date(since - 1000), new Date(since - 1000));
  assert.deepEqual(
    changedFiles(dir, since, ["src/a.py"]).map((c) => c.path),
    ["src/a.py"],
  );
  assert.equal(changedFiles(dir, since, ["src/a.py", "vendor/lib/x.py"]), null);
  // Written during the session, the folder is a change whose files are not known.
  fs.utimesSync(nested, new Date(), new Date());
  assert.equal(changedFiles(dir, since), null);
  fs.rmSync(path.join(dir, "vendor"), { recursive: true });
  // More files than the bound.
  for (let i = 0; i < 51; i++) fs.writeFileSync(path.join(dir, `gen${i}.py`), "x");
  assert.equal(changedFiles(dir, since), null);
});

test("the SessionEnd hook posts the changed files with the capture, and none when they are not known", async () => {
  const { dir } = checkout();
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "loom-session-memory-hook-"));
  const posts = [];
  const server = http.createServer((req, res) => {
    let body = "";
    req.on("data", (c) => (body += c));
    req.on("end", () => {
      posts.push({ url: req.url, body: JSON.parse(body) });
      res.writeHead(200, { "content-type": "application/json" });
      res.end("{}");
    });
  });
  await new Promise((r) => server.listen(0, "127.0.0.1", r));
  const b64 = (o) => Buffer.from(JSON.stringify(o)).toString("base64url");
  const env = hostEnv({
    ...process.env,
    TMPDIR: tmp,
    HOME: tmp,
    LOOM_BASE_URL: `http://127.0.0.1:${server.address().port}`,
    LOOM_API_KEY: `${b64({ alg: "none" })}.${b64({ org: "o", namespaces: ["coding"], sub: "t" })}.sig`,
    LOOM_NAMESPACE: "coding",
    LOOM_PROJECT_NAME: "x",
  });
  // The session began a minute ago; its edit tool wrote `edited`.
  const began = new Date(Date.now() - 60_000).toISOString();
  const sent = async (session_id, edited, later = []) => {
    const transcript = path.join(tmp, `${session_id}.jsonl`);
    const reply = [
      { type: "text", text: "Fixed: parse_header returns an empty tuple." },
      { type: "tool_use", id: "t1", name: "Edit", input: { file_path: edited } },
    ];
    const rows = [
      { type: "user", timestamp: began, message: { role: "user", content: "Fix the crash on an empty header." } },
      { type: "assistant", timestamp: began, message: { role: "assistant", content: reply } },
      ...later,
    ];
    fs.writeFileSync(transcript, rows.map((o) => JSON.stringify(o)).join("\n") + "\n");
    const hook = fileURLToPath(new URL("../hooks/loom-session-memory.mjs", import.meta.url));
    const child = spawn(process.execPath, [hook, "SessionEnd"], { env, stdio: ["pipe", "ignore", "ignore"] });
    child.stdin.end(JSON.stringify({ session_id, transcript_path: transcript, cwd: dir }));
    const post = () => posts.find((p) => p.url === "/v1/memory.set_from_messages" && p.body.session_id === session_id);
    for (const deadline = Date.now() + 20_000; !post() && Date.now() < deadline; )
      await new Promise((r) => setTimeout(r, 20));
    assert.ok(post(), `no capture posted for ${session_id}`);
    return post().body;
  };
  try {
    fs.writeFileSync(path.join(dir, "src/a.py"), "two\n");
    const written = new Date(fs.statSync(path.join(dir, "src/a.py")).mtimeMs).toISOString();
    const inside = await sent("s-inside", path.join(dir, "src/a.py"));
    assert.equal(inside.messages.length, 2);
    assert.deepEqual(inside.changed_files, [{ path: "src/a.py", modified_at: written }]);
    // The change is in no commit yet, so the capture names none.
    const wrote = [path.join(dir, "src/a.py")];
    assert.equal(await changeCommit(dir, Date.now() - 60_000, wrote), "");
    assert.deepEqual(
      inside.extra_tags.filter((t) => t.startsWith("change:")),
      [],
    );
    // An edit outside the checkout: the capture goes without the field.
    const outside = await sent("s-outside", path.join(tmp, "elsewhere.py"));
    assert.equal(outside.messages.length, 2);
    assert.equal("changed_files" in outside, false);
    // A transcript longer than the hook reads: its tail shows neither when the
    // session began nor the edit above, so the capture goes without the field.
    const at = new Date(Date.now() + 1000).toISOString();
    const output = [{ type: "tool_result", tool_use_id: "t2", content: "x".repeat(8 * 1024 * 1024) }];
    const long = await sent("s-long", path.join(dir, "src/a.py"), [
      { type: "user", timestamp: at, message: { role: "user", content: output } },
      { type: "user", timestamp: at, message: { role: "user", content: "Run the tests once more." } },
      {
        type: "assistant",
        timestamp: at,
        message: { role: "assistant", content: [{ type: "text", text: "5 passed in 0.2s." }] },
      },
    ]);
    assert.equal(long.messages.length, 2);
    assert.equal("changed_files" in long, false);
    // The session committed its change: the capture names the commit that holds it.
    execFileSync("git", ["-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "-m", "fix a", "src/a.py"], {
      cwd: dir,
    });
    const head = execFileSync("git", ["rev-parse", "HEAD"], { cwd: dir, encoding: "utf8" }).trim();
    const committed = await sent("s-committed", path.join(dir, "src/a.py"));
    assert.deepEqual(
      committed.changed_files.map((c) => c.path),
      ["src/a.py"],
    );
    assert.ok(committed.extra_tags.includes(`change:${head}`), committed.extra_tags.join(" "));
    const began = Date.now() - 60_000;
    assert.equal(await changeCommit(dir, began, wrote), head);
    assert.equal(await changeCommit(dir, began, ["src/a.py"]), head, "a path relative to the session's folder");
    // No commit made since the session began touches the file: the session's change is in none.
    assert.equal(await changeCommit(dir, Date.now() + 60_000, wrote), "");
    assert.equal(await changeCommit(dir, 0, wrote), "", "no start time, nothing known");
    assert.equal(await changeCommit(dir, began), "", "no edit-tool call says which commit is the session's");
    assert.equal(await changeCommit(dir, began, [...wrote, path.join(tmp, "elsewhere.py")]), "");
    // A second file the tool wrote, which the commit does not touch.
    assert.equal(await changeCommit(dir, began, [...wrote, path.join(dir, "src/b.py")]), "");
  } finally {
    server.close();
    // The flusher removes its job once the post is answered.
    for (const deadline = Date.now() + 20_000; Date.now() < deadline; ) {
      if (!fs.readdirSync(tmp).some((name) => name.startsWith("loom-flush-"))) break;
      await new Promise((r) => setTimeout(r, 20));
    }
    fs.rmSync(tmp, { recursive: true, force: true });
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test("a session that ends on a branch without its commit names no commit", async () => {
  const { dir } = checkout();
  const git = (...args) =>
    execFileSync("git", ["-c", "user.email=t@t", "-c", "user.name=t", ...args], { cwd: dir, encoding: "utf8" }).trim();
  try {
    const began = Date.now() - 60_000;
    const wrote = [path.join(dir, "src/a.py")];
    const trunk = git("rev-parse", "--abbrev-ref", "HEAD");
    // The session commits its fix on a branch of its own.
    git("checkout", "-q", "-b", "fix");
    fs.writeFileSync(path.join(dir, "src/a.py"), "two\n");
    git("commit", "-q", "-m", "fix a", "src/a.py");
    const fix = git("rev-parse", "HEAD");
    assert.equal(await changeCommit(dir, began, wrote), fix);
    // It then checks out the trunk, which another change has moved on since the
    // session began: a clean checkout on a new commit that lacks the fix.
    git("checkout", "-q", trunk);
    fs.writeFileSync(path.join(dir, "README.md"), "newer\n");
    git("add", "README.md");
    git("commit", "-q", "-m", "newer work");
    assert.throws(() => git("merge-base", "--is-ancestor", fix, "HEAD"), "the trunk's history lacks the fix");
    assert.equal(await changeCommit(dir, began, wrote), "");
    // Once the trunk has the fix in its history, its tip holds it.
    git("merge", "-q", "--no-edit", "fix");
    assert.equal(await changeCommit(dir, began, wrote), git("rev-parse", "HEAD"));
    // An untracked file is a change no commit holds, also where status hides it.
    git("config", "status.showUntrackedFiles", "no");
    fs.writeFileSync(path.join(dir, "src/new.py"), "x\n");
    assert.equal(await changeCommit(dir, began, wrote), "");
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});
