// What a tool call leaves for the capture hook to record: the answer the
// launcher exits on before it loads the client, so each case here is one the
// capture hook (hooks/loom-capture.mjs) records, or records nothing of.
import "./temp-home.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";

import { codeStashPath, followsCodeAnswer, recordsToolCall } from "../lib/after-tool.mjs";

const SESSION = "after-tool-1";
const LOOM = "mcp__plugin_loom_loom__";
const call = (tool_name, tool_input = {}) => ({ session_id: SESSION, tool_name, tool_input });
const read = call("Read", { file_path: "/work/parser.py" });
const grep = call("Bash", { command: "grep -n combine parser.py | head -5" });
const slice = call("Bash", { command: "sed -n 1,40p parser.py" });

/** `fn(tmp)` with an empty temp directory, removed afterwards. */
function withTmp(fn) {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "loom-after-tool-"));
  try {
    return fn(tmp);
  } finally {
    fs.rmSync(tmp, { recursive: true, force: true });
  }
}

/** A temp directory in which the session holds a code answer. */
function withTrace(fn) {
  return withTmp((tmp) => {
    fs.writeFileSync(codeStashPath(SESSION, tmp), JSON.stringify([{ ts: Date.now(), traceId: "t1", paths: [] }]));
    return fn(tmp);
  });
}

test("with the memory plane every tool the capture hook observes is recorded, and a meta tool is not", () => {
  withTmp((tmp) => {
    for (const LOOM_MODE of ["memory", "both"]) {
      for (const c of [read, grep, slice, call("Glob"), call("Edit"), call("WebFetch"), call("mcp__other__query")]) {
        assert.equal(recordsToolCall(c, { LOOM_MODE }, tmp), true, `${LOOM_MODE} ${c.tool_name}`);
      }
      // A call with no tool name is observed as `unknown`.
      assert.equal(recordsToolCall({ session_id: SESSION }, { LOOM_MODE }, tmp), true);
    }
    for (const tool of ["ToolSearch", "TodoWrite", "Skill", "AskUserQuestion", "ExitPlanMode"]) {
      assert.equal(recordsToolCall(call(tool), { LOOM_MODE: "memory" }, tmp), false, tool);
      assert.equal(recordsToolCall(call(tool), { LOOM_MODE: "both" }, tmp), false, tool);
    }
  });
});

test("the skip list the capture hook reads decides: LOOM_OBSERVE_SKIP_TOOLS overrides it", () => {
  withTmp((tmp) => {
    const env = { LOOM_MODE: "memory", LOOM_OBSERVE_SKIP_TOOLS: "Read,mcp__other__*" };
    assert.equal(recordsToolCall(read, env, tmp), false);
    assert.equal(recordsToolCall(call("mcp__other__query"), env, tmp), false);
    assert.equal(recordsToolCall(call("TodoWrite"), env, tmp), true);
  });
});

test("a Loom memory read is recorded for its served keys, whatever the skip list says", () => {
  withTmp((tmp) => {
    const env = { LOOM_MODE: "memory", LOOM_OBSERVE_SKIP_TOOLS: `${LOOM}*` };
    for (const tool of ["loom_search", "loom_memory_get"]) {
      assert.equal(recordsToolCall(call(LOOM + tool), env, tmp), true, tool);
    }
    assert.equal(recordsToolCall(call(`${LOOM}loom_memory_set`), env, tmp), false);
    assert.equal(recordsToolCall(call(`${LOOM}loom_search`), { LOOM_MODE: "code" }, tmp), false);
  });
});

test("in code mode a session that asked the index nothing records no tool call", () => {
  withTmp((tmp) => {
    const env = { LOOM_MODE: "code" };
    const calls = [read, grep, slice, call("Grep", { pattern: "x" }), call("Glob"), call("Edit"), call("WebFetch")];
    for (const c of [...calls, call("ToolSearch"), call("Bash", { command: "python3 -m pytest -q" })]) {
      assert.equal(recordsToolCall(c, env, tmp), false, `${c.tool_name} ${c.tool_input.command || ""}`);
    }
  });
});

test("in code mode a Loom code answer is recorded, and while one is held so are the read and the grep after it", () => {
  withTmp((tmp) => {
    for (const tool of ["loom_code_search", "loom_code_symbol", "loom_code_grep", "loom_code_edit_context"]) {
      assert.equal(recordsToolCall(call(LOOM + tool), { LOOM_MODE: "code" }, tmp), true, tool);
      assert.equal(recordsToolCall(call(LOOM + tool), { LOOM_MODE: "both" }, tmp), true, tool);
      // Memory mode reports no outcome: the call is an observation, which this skip list leaves out.
      const skipped = { LOOM_MODE: "memory", LOOM_OBSERVE_SKIP_TOOLS: `${LOOM}*` };
      assert.equal(recordsToolCall(call(LOOM + tool), skipped, tmp), false, tool);
    }
  });
  withTrace((tmp) => {
    const env = { LOOM_MODE: "code" };
    for (const c of [read, grep, call("Grep", { pattern: "x" }), call("Bash", { command: "rg -n combine src" })]) {
      assert.equal(recordsToolCall(c, env, tmp), true, `${c.tool_name} ${c.tool_input.command || ""}`);
    }
    // Neither a read nor a grep: the trace says nothing about it.
    for (const c of [slice, call("Glob"), call("Edit"), call("Bash", { command: "python3 -m pytest -q" })]) {
      assert.equal(recordsToolCall(c, env, tmp), false, `${c.tool_name} ${c.tool_input.command || ""}`);
    }
    // Another session's trace is not this one's.
    assert.equal(recordsToolCall({ ...read, session_id: "another" }, env, tmp), false);
  });
});

test("followsCodeAnswer: a Read of a file, the Grep tool and a shell rg or grep; nothing else", () => {
  assert.equal(followsCodeAnswer("Read", { file_path: "/work/a.py" }), "read");
  assert.equal(followsCodeAnswer("Read", {}), "");
  assert.equal(followsCodeAnswer("Grep", { pattern: "x" }), "grep");
  assert.equal(followsCodeAnswer("Bash", { command: "grep -rn x src" }), "grep");
  assert.equal(followsCodeAnswer("Bash", { command: "cd src; rg x" }), "grep");
  assert.equal(followsCodeAnswer("Bash", { command: "cat a.py | grep x" }), "grep");
  // An argv array, as Codex's shell tool sends one.
  assert.equal(followsCodeAnswer("Bash", { command: ["bash", "-lc", "grep -n x a.py"] }), "grep");
  assert.equal(followsCodeAnswer("Bash", { command: "sed -n 1,5p a.py" }), "");
  assert.equal(followsCodeAnswer("Bash", { command: "pgrep node" }), "");
  assert.equal(followsCodeAnswer("Edit", { file_path: "/work/a.py" }), "");
});
