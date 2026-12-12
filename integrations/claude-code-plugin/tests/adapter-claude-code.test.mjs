// Claude Code's adapter: its recorded payloads as the policy's calls, each
// verdict as the exact bytes Claude Code reads, and the entry, started as
// Claude Code starts it, printing the allow output and exiting 0 whatever
// fails or hangs.
import "./temp-home.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { ALLOW_BY_CLIENT } from "../lib/allow-output.mjs";
import { ALLOW_OUTPUT, CLIENT, parse, reply } from "../lib/adapters/claude-code.mjs";
import { CLIENT_IDS } from "../lib/code-contract.mjs";
import { DENYING_POLICY, PLUGIN, STALLING_MODULE, payload, pluginCopy, runEntry } from "./code-hook-entry.mjs";

const CWD = "/work/repo";
const posix = process.platform !== "win32";

test("Claude Code's Read, Grep and Bash payloads are the policy's calls; any other tool is not judged", () => {
  const base = { client: "claude-code", session_id: "0b9d3c1e-cc01", cwd: CWD, prompt_id: "" };
  assert.deepEqual(parse(payload("claude-code", "read", CWD)), {
    ...base,
    tool_use_id: "toolu_01read",
    tool: "Read",
    kind: "read",
    read: { path: `${CWD}/src/a.cpp`, offset: 10, limit: 40 },
  });
  const grep = payload("claude-code", "grep-lines", CWD);
  assert.deepEqual(parse(grep), {
    ...base,
    tool_use_id: "toolu_02grep",
    tool: "Grep",
    kind: "grep",
    grep: { pattern: "f1", path: "src/a.cpp", output_mode: undefined, input: grep.tool_input, wants_lines: true },
  });
  // Asking for an output mode is not asking for lines.
  const listed = { ...grep, tool_input: { ...grep.tool_input, output_mode: "files_with_matches" } };
  assert.equal(parse(listed).grep.wants_lines, false);
  assert.deepEqual(parse(payload("claude-code", "bash-gh", CWD)), {
    ...base,
    tool_use_id: "toolu_03bash",
    tool: "Bash",
    kind: "shell",
    shell: { command: 'gh issue list --search "merge hangs"', cwd: CWD },
  });
  for (const other of [{ tool_name: "Edit", tool_input: { file_path: "a" } }, { tool_name: "" }, {}]) {
    assert.equal(parse(other), null);
  }
});

test("a session or prompt id is read as text, and a prompt and turn that disagree name no prompt", () => {
  const call = parse({ tool_name: "Read", session_id: 42, prompt_id: "p1", turn_id: "p1", tool_input: [] });
  assert.deepEqual([call.session_id, call.prompt_id, call.read.path], ["42", "p1", ""]);
  assert.equal(parse({ tool_name: "Read", prompt_id: "p1", turn_id: "t2" }).prompt_id, "");
  assert.equal(parse({ tool_name: "Read" }).cwd, process.cwd());
});

test("each verdict is the exact output Claude Code reads", () => {
  assert.equal(CLIENT, "claude-code");
  assert.ok(CLIENT_IDS.includes(CLIENT));
  assert.equal(ALLOW_OUTPUT, ALLOW_BY_CLIENT[CLIENT]);
  assert.deepEqual(reply({ action: "allow", events: [] }), { stdout: ALLOW_OUTPUT, exitCode: 0 });
  assert.deepEqual(reply({ action: "deny", text: "no", events: [] }), {
    stdout:
      '{"hookSpecificOutput":{"hookEventName":"PreToolUse","permissionDecision":"deny","permissionDecisionReason":"no"}}',
    exitCode: 0,
  });
  assert.deepEqual(reply({ action: "rewrite", input: { pattern: "x", output_mode: "content" }, events: [] }), {
    stdout:
      '{"hookSpecificOutput":{"hookEventName":"PreToolUse","updatedInput":{"pattern":"x","output_mode":"content"}}}',
    exitCode: 0,
  });
});

test("no adapter writes an allow literal of its own", () => {
  const dir = path.join(PLUGIN, "lib", "adapters");
  for (const name of fs.readdirSync(dir)) {
    const src = fs.readFileSync(path.join(dir, name), "utf8");
    assert.match(src, /^export const ALLOW_OUTPUT = ALLOW_BY_CLIENT\[CLIENT\];$/m, name);
    assert.doesNotMatch(src, /ALLOW_OUTPUT\s*=\s*["'`{]/, name);
  }
});

test("the entry prints the policy's verdict, and the allow output for a payload it cannot read", async () => {
  const copy = pluginCopy({ "lib/code-policy.mjs": DENYING_POLICY });
  try {
    const judged = await runEntry(copy.entry, ["PreToolUse"], payload("claude-code", "read", CWD));
    assert.equal(judged.status, 0);
    assert.equal(
      judged.stdout,
      '{"hookSpecificOutput":{"hookEventName":"PreToolUse","permissionDecision":"deny","permissionDecisionReason":"judged claude-code read"}}\n',
    );
    // An unknown client name is read as Claude Code; a prototype key selects no adapter.
    for (const name of ["constructor", "__proto__", "nobody"]) {
      const r = await runEntry(copy.entry, ["PreToolUse", name], payload("claude-code", "read", CWD));
      assert.match(r.stdout, /judged claude-code read/, name);
    }
    for (const input of ["", "not json", "[1,2]", '"text"', JSON.stringify({ tool_name: "Edit" })]) {
      const r = await runEntry(copy.entry, ["PreToolUse"], input);
      assert.deepEqual([r.status, r.stdout, r.stderr], [0, ALLOW_BY_CLIENT["claude-code"], ""], input);
    }
  } finally {
    copy.cleanup();
  }
});

test("an adapter or policy that throws, and one that never finishes, give the allow output and exit 0", async () => {
  const cases = [
    [{ "lib/adapters/claude-code.mjs": "throw new Error('adapter failed to load');\n" }, false],
    [{ "lib/code-policy.mjs": "export async function judge() { throw new Error('policy failed'); }\n" }, false],
    [{ "lib/code-policy.mjs": STALLING_MODULE }, true],
    [{ "lib/adapters/claude-code.mjs": `${STALLING_MODULE}await new Promise(() => {});\n` }, true],
  ];
  for (const [replaced, stalls] of cases) {
    const copy = pluginCopy(replaced);
    try {
      const r = await runEntry(copy.entry, ["PreToolUse"], payload("claude-code", "read", CWD), {
        env: { LOOM_SHUNT_RESOLVE_TIMEOUT_MS: "1000" },
      });
      const what = Object.keys(replaced)[0];
      assert.deepEqual([r.status, r.stdout, r.stderr], [0, ALLOW_BY_CLIENT["claude-code"], ""], what);
      // A stall ends at the deadline: the repository lookup's bound plus four seconds.
      if (stalls) assert.ok(r.ms >= 4900 && r.ms < 9000, `${what}: ${r.ms} ms`);
    } finally {
      copy.cleanup();
    }
  }
});

test("a closed stdout ends the hook with exit 0", { skip: !posix }, async () => {
  const copy = pluginCopy({ "lib/code-policy.mjs": DENYING_POLICY });
  try {
    const r = await runEntry(copy.entry, ["PreToolUse"], payload("claude-code", "read", CWD), { closeStdout: true });
    assert.deepEqual([r.status, r.stderr], [0, ""]);
  } finally {
    copy.cleanup();
  }
});
