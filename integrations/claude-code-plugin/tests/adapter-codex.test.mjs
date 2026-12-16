// Codex's adapter: its shell tool, whose input may be an argv array and may
// name the directory the command runs in, as the policy's call; Claude Code's
// output shapes for the verdict; the entry, started with `codex` after the
// event as the Codex plugin's hooks.json starts it; and the start hook of a
// Codex fork.
import "./temp-home.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { ALLOW_BY_CLIENT } from "../lib/allow-output.mjs";
import {
  ALLOW_OUTPUT,
  CLIENT,
  READ_CAPS,
  SHELL_PREFIX,
  mcpTool,
  parse,
  reply,
  sessionOf,
} from "../lib/adapters/codex.mjs";
import { MAX_REFUSAL_CHARS, readAnswer, refusalText } from "../lib/code-shunt.mjs";
import { reply as claudeReply } from "../lib/adapters/claude-code.mjs";
import { CLIENT_IDS } from "../lib/code-contract.mjs";
import { durablePath, writeDurable } from "../lib/durable-state.mjs";
import { newRecord, sessionView } from "../lib/session-lineage.mjs";
import { DENYING_POLICY, payload, pluginCopy, runEntry } from "./code-hook-entry.mjs";
import { hostEnv, withEnv } from "./host-env.mjs";

const CWD = path.resolve("/work/repo");

test("a Codex shell call is the policy's call, run in its workdir, with the turn as its prompt", () => {
  const src = path.join(CWD, "src");
  assert.deepEqual(parse(payload("codex", "shell-argv", CWD)), {
    client: "codex",
    session_id: "019a-cx01",
    tool_use_id: "call_01shell",
    prompt_id: "turn-7",
    cwd: src,
    tool: "shell",
    kind: "shell",
    // The `bash -lc` wrapper is stripped.
    shell: { command: "cat a.cpp", cwd: src },
    enforce: true,
  });
  const exec = parse(payload("codex", "exec-command", CWD));
  assert.deepEqual(
    [exec.tool, path.resolve(exec.cwd), exec.shell.command],
    ["exec_command", CWD, "grep -n renameTempPartAndAdd src/a.h"],
  );
  // An absolute workdir is the directory; the other shell tool names are shell calls too.
  for (const tool_name of ["Bash", "local_shell"]) {
    const call = parse({ tool_name, cwd: CWD, tool_input: { command: "ls", workdir: "/elsewhere" } });
    assert.equal(call.shell.cwd, path.resolve("/elsewhere"), tool_name);
  }
});

test("Codex has no Read or Grep tool: a payload that names another tool is not judged", () => {
  for (const tool_name of ["Read", "Grep", "apply_patch", ""]) {
    assert.equal(parse({ tool_name, cwd: CWD, tool_input: { file_path: "a" } }), null, tool_name);
  }
});

test("a Codex call of the Loom tool an answer names is a tool_call; another Loom tool is not judged", () => {
  const base = { cwd: CWD, session_id: "019a-cx01", turn_id: "turn-7", tool_input: { name: "f" } };
  for (const [tool_name, op] of [
    ["mcp__loom__loom_code_symbol", "code.symbol"],
    ["mcp__plugin_loom_loom__loom_code_callers", "code.callers"],
  ]) {
    const call = parse({ ...base, tool_name });
    assert.deepEqual(
      [call.client, call.session_id, call.prompt_id, call.cwd, call.tool, call.kind, call.tool_call, call.enforce],
      ["codex", "019a-cx01", "turn-7", CWD, mcpTool(op), "tool_call", { op }, true],
      tool_name,
    );
  }
  for (const tool_name of ["mcp__loom__loom_code_read", "mcp__loom__loom_memory_get", "loom_code_symbols"]) {
    assert.equal(parse({ ...base, tool_name }), null, tool_name);
  }
  // Codex documents no cap on what one call shows the model.
  assert.deepEqual(READ_CAPS, {});
});

test("Codex hands the hook its Loom MCP calls, as recorded: a symbol lookup is a tool_call, a rename plan a rename_plan", () => {
  // Recorded from Codex 0.177.3 with the plugin installed (tests/fixtures/hook-payloads/codex):
  // row 6 of the follow table is measured for Codex (server/code/domain/clients.py).
  const symbol = parse(payload("codex", "mcp-symbol", CWD));
  assert.deepEqual(
    [symbol.session_id, symbol.tool_use_id, symbol.prompt_id, symbol.cwd, symbol.kind, symbol.tool_call],
    [
      "01a2741a-e507-72c1-8797-75d73b692a23",
      "call_1",
      "01a2741a-e51c-7670-a2b6-be13f455a676",
      CWD,
      "tool_call",
      { op: "code.symbol" },
    ],
  );
  const rename = parse(payload("codex", "mcp-rename-plan", CWD));
  assert.deepEqual(
    [rename.tool, rename.tool_use_id, rename.kind, rename.rename_plan],
    ["mcp__loom__loom_code_rename_plan", "call_2", "rename_plan", { input: { name: "f0", new_name: "f1" } }],
  );
});

test("a Codex call of the Loom rename-plan tool is a rename_plan, and its filled input runs allowed", () => {
  const input = { name: "Store.put", new_name: "Store.save" };
  for (const tool_name of ["mcp__loom__loom_code_rename_plan", "mcp__plugin_loom_loom__loom_code_rename_plan"]) {
    const call = parse({ cwd: CWD, session_id: "019a-cx01", turn_id: "turn-7", tool_name, tool_input: input });
    assert.deepEqual(call, {
      client: "codex",
      session_id: "019a-cx01",
      tool_use_id: "",
      prompt_id: "turn-7",
      enforce: true,
      cwd: CWD,
      tool: tool_name,
      kind: "rename_plan",
      rename_plan: { input },
    });
  }
  const verdict = { action: "rewrite", input: { ...input, changed_paths: ["a.py"] }, events: [], decision: "allow" };
  const { stdout } = reply(verdict);
  assert.equal(
    stdout,
    '{"hookSpecificOutput":{"hookEventName":"PreToolUse","permissionDecision":"allow",' +
      '"updatedInput":{"name":"Store.put","new_name":"Store.save","changed_paths":["a.py"]}}}',
  );
  assert.deepEqual(reply(verdict), claudeReply(verdict));
});

test("Codex reads Claude Code's output, with its own allow output", () => {
  assert.equal(CLIENT, "codex");
  assert.ok(CLIENT_IDS.includes(CLIENT));
  assert.equal(ALLOW_OUTPUT, ALLOW_BY_CLIENT[CLIENT]);
  assert.equal(SHELL_PREFIX, "Bash");
  assert.equal(sessionOf(payload("codex", "shell-argv", CWD)), "019a-cx01");
  assert.deepEqual(reply({ action: "allow", events: [] }), { stdout: ALLOW_OUTPUT, exitCode: 0 });
  const deny = { action: "deny", text: "no", events: [] };
  assert.deepEqual(reply(deny), claudeReply(deny));
  const rewrite = { action: "rewrite", input: { pattern: "x", output_mode: "content" }, events: [] };
  assert.deepEqual(reply(rewrite), claudeReply(rewrite));
});

test("a refusal of the maximum size reaches Codex whole, naming its MCP tools", () => {
  // Codex runs the same scripts, CLAUDE_PLUGIN_ROOT or not: its model sees the tool as the server lists it.
  withEnv({ CLAUDE_PLUGIN_ROOT: "/plugin" }, () => assert.equal(mcpTool("code.outline"), "loom_code_outline"));
  const declarations = Array.from({ length: 400 }, (_, i) => ({
    qualified_name: `pkg.module.Class.method_${i}`,
    signature: `def method_${i}(self, context, limit)`,
    start_line: i * 10 + 1,
    end_line: i * 10 + 9,
  }));
  const answer = readAnswer({ path: "a.py", lineCount: 4000, sha: "abc", namespace: "n", declarations, mcpTool });
  const text = refusalText({ sha: "abc", tool: "cat", path: "a.py", answer });
  assert.ok(text.length <= MAX_REFUSAL_CHARS, String(text.length));
  assert.match(text, /more declarations omitted; call loom_code_outline path="a\.py" namespace="n" for all\n/);
  const { stdout } = reply({ action: "deny", text, events: [] });
  assert.equal(JSON.parse(stdout).hookSpecificOutput.permissionDecisionReason, text);
});

test("the entry started with `codex` judges a shell call and lets a Read payload run", async () => {
  const copy = pluginCopy({ "lib/code-policy.mjs": DENYING_POLICY });
  try {
    const shell = await runEntry(copy.entry, ["PreToolUse", "codex"], payload("codex", "shell-argv", CWD));
    assert.equal(shell.status, 0);
    assert.equal(
      shell.stdout,
      '{"hookSpecificOutput":{"hookEventName":"PreToolUse","permissionDecision":"deny","permissionDecisionReason":"judged codex shell"}}\n',
    );
    const read = await runEntry(copy.entry, ["PreToolUse", "codex"], payload("claude-code", "read", CWD));
    assert.deepEqual([read.status, read.stdout], [0, ALLOW_BY_CLIENT.codex]);
    // LOOM_CLIENT names the client when the arguments do not, or name one hookClient rejects.
    for (const args of [["PreToolUse"], ["PreToolUse", "x"]]) {
      const named = await runEntry(copy.entry, args, payload("claude-code", "read", CWD), {
        env: { LOOM_CLIENT: "codex" },
      });
      assert.deepEqual([named.status, named.stdout], [0, ALLOW_BY_CLIENT.codex], args.join(" "));
    }
  } finally {
    copy.cleanup();
  }
});

test("a Codex adapter that fails to load gives Codex's allow output and exit 0", async () => {
  const copy = pluginCopy({ "lib/adapters/codex.mjs": "throw new Error('adapter failed to load');\n" });
  try {
    const r = await runEntry(copy.entry, ["PreToolUse", "codex"], payload("codex", "shell-argv", CWD));
    assert.deepEqual([r.status, r.stdout, r.stderr], [0, ALLOW_BY_CLIENT.codex, ""]);
  } finally {
    copy.cleanup();
  }
});

test("a Codex fork start carries the parent's workstream", async (t) => {
  const dir = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "loom-codex-fork-")));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  const env = { HOME: dir };
  const work = { name: "ledger-move", org: "o", namespace: "coding", at_ms: 1 };
  writeDurable(durablePath("sessions", "parent-cx", { env }), {
    ...newRecord({ session_id: "parent-cx" }, 1, "codex"),
    work,
  });
  // A Codex fork writes its own session_meta row, then the one it copied.
  const transcript = path.join(dir, "child.jsonl");
  const meta = (id) => JSON.stringify({ type: "session_meta", payload: { id } });
  fs.writeFileSync(transcript, `${meta("child-cx")}\n${meta("parent-cx")}\n`);
  const start = fileURLToPath(new URL("../../codex-plugin/hooks/loom-session-start.mjs", import.meta.url));
  await new Promise((resolve) => {
    const child = spawn(process.execPath, [start, "SessionStart", "codex"], {
      cwd: dir,
      env: hostEnv({
        PATH: process.env.PATH,
        HOME: dir,
        TMPDIR: dir,
        LOOM_BASE_URL: "http://127.0.0.1:9",
        LOOM_AUTO_SIGNUP: "off",
      }),
      stdio: ["pipe", "ignore", "ignore"],
    });
    child.on("close", resolve);
    child.stdin.end(
      JSON.stringify({
        hook_event_name: "SessionStart",
        session_id: "child-cx",
        source: "fork",
        transcript_path: transcript,
        cwd: dir,
      }),
    );
  });
  assert.deepEqual(sessionView("child-cx", { env }).work, work);
});
