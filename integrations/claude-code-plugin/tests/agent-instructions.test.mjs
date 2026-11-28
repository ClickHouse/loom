// The instruction block setup writes into a repository's CLAUDE.md or
// AGENTS.md: each mode's text, writing, updating and removing it, and the
// session-start line and status check for a checkout without it.
import "./temp-home.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import { execFileSync, spawnSync } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";
import {
  applyInstructions,
  blockState,
  instructionBlock,
  instructionFile,
  setupMode,
  setupNotice,
  withBlock,
  withoutBlock,
} from "../lib/agent-instructions.mjs";
import { saveInstall } from "../lib/plugin-options.mjs";
import { hostEnv } from "./host-env.mjs";

process.env.LOOM_HOOK_NO_MAIN = "1";
const { clientStatus } = await import("../bin/loom-client-status.mjs");

const scratch = () => fs.mkdtempSync(path.join(os.tmpdir(), "loom-instructions-"));
const words = (block) =>
  block
    .split("\n")
    .slice(1, -1)
    .join(" ")
    .split(/\s+/)
    .filter((w) => /[A-Za-z]/.test(w)).length;

test("each mode's block names its own first call, stays short and promises nothing", () => {
  const code = instructionBlock("code");
  const memory = instructionBlock("memory");
  const both = instructionBlock("both");
  // The call comes first, and knowing the answer already is no exception.
  const codeCall =
    /make `loom_code_search` \(the task as `query`\) your first code lookup, before any search or file read, also when you already know the file or symbol/;
  const memoryCall =
    /Start every task with `loom_context_pack` \(the task as `query`\), also when the task looks small/;
  assert.match(code, codeCall);
  assert.doesNotMatch(code, /loom_context_pack|memory/);
  assert.match(memory, memoryCall);
  assert.doesNotMatch(memory, /loom_code_search|index/);
  assert.match(both, memoryCall);
  assert.match(both, codeCall);
  assert.ok(both.indexOf("loom_context_pack") < both.indexOf("loom_code_search"));
  assert.equal(instructionBlock("nonsense"), both, "an unknown mode is `both`, as for the install");
  for (const block of [code, both]) {
    // When not to use Loom: working-copy changes and files outside the index.
    assert.match(block, /use your own tools for working-copy changes and files it lacks/);
  }
  // Every request re-reads the block: one call's text under 120 words, two calls' under 140.
  for (const [block, budget] of [
    [code, 120],
    [memory, 120],
    [both, 140],
  ]) {
    assert.ok(words(block) < budget, `${words(block)} words`);
    assert.match(block, /not a complete or current account/);
    assert.match(block, /If a Loom call fails or returns nothing useful, continue without it\./);
    // Stated as facts and triggers: no command in capitals, no ban on the agent's own tools.
    assert.doesNotMatch(block, /\b(MUST|ALWAYS|NEVER|IMPORTANT|DO NOT)\b/);
    assert.doesNotMatch(block, /instead of|do not (use|grep|read)|never (use|grep|read)/i);
    assert.match(block, /^<!-- loom:start [^>]*-->\n\n## Loom\n\n/);
    assert.match(block, /\n\n<!-- loom:end -->$/);
  }
});

test("withBlock appends once, replaces in place and keeps the rest of the file byte for byte", () => {
  const code = instructionBlock("code");
  const both = instructionBlock("both");
  assert.equal(withBlock("", code), `${code}\n`);
  assert.equal(withBlock("# Rules\n", code), `# Rules\n\n${code}\n`);
  assert.equal(withBlock("# Rules", code), `# Rules\n\n${code}\n`);
  assert.equal(withBlock("# Rules\n\n", code), `# Rules\n\n${code}\n`);
  const once = withBlock("# Rules\n", code);
  assert.equal(withBlock(once, code), once, "a second write changes nothing");
  const middle = `# Rules\n\n${code}\n\n## After\n\nkept $& $1\n`;
  const updated = withBlock(middle, both);
  assert.equal(updated, `# Rules\n\n${both}\n\n## After\n\nkept $& $1\n`);
  assert.equal(updated.match(/loom:start/g).length, 1, "never a second block");
});

test("withoutBlock undoes withBlock", () => {
  const block = instructionBlock("both");
  for (const original of ["", "# Rules\n", "# Rules\n\ntext\n"]) {
    assert.equal(withoutBlock(withBlock(original, block)), original);
  }
  assert.equal(withoutBlock(`# Rules\n\n${block}\n\n## After\n`), "# Rules\n\n## After\n");
  assert.equal(withoutBlock(`${block}\n\n## After\n`), "## After\n");
  assert.equal(withoutBlock("# Rules\n"), "# Rules\n", "no block: unchanged");
});

test("blockState tells a current block from another mode's and from none", () => {
  assert.equal(blockState("", "code"), "missing");
  assert.equal(blockState("# Rules\n", "code"), "missing");
  assert.equal(blockState(withBlock("# Rules\n", instructionBlock("code")), "code"), "current");
  assert.equal(blockState(withBlock("# Rules\n", instructionBlock("code")), "both"), "outdated");
  const edited = withBlock("", instructionBlock("code")).replace("## Loom", "## Loom (edited)");
  assert.equal(blockState(edited, "code"), "outdated");
  // A formatter that re-wraps the lines has not changed the block.
  const wrapped = withBlock("# Rules\n", instructionBlock("code")).replace(/ (before|also|your) /g, "\n  $1 ");
  assert.notEqual(wrapped, withBlock("# Rules\n", instructionBlock("code")));
  assert.equal(blockState(wrapped, "code"), "current");
});

test("the block goes in CLAUDE.md for Claude Code, AGENTS.md for Codex or when CLAUDE.md imports it", () => {
  const root = scratch();
  assert.equal(instructionFile(root, "claude-code"), path.join(root, "CLAUDE.md"));
  assert.equal(instructionFile(root, "codex"), path.join(root, "AGENTS.md"));
  fs.writeFileSync(path.join(root, "CLAUDE.md"), "@AGENTS.md\n\n## Claude Code\n");
  assert.equal(instructionFile(root, "claude-code"), path.join(root, "AGENTS.md"));
  // A block already in CLAUDE.md stays where it is.
  fs.writeFileSync(path.join(root, "CLAUDE.md"), withBlock("@AGENTS.md\n", instructionBlock("both")));
  assert.equal(instructionFile(root, "claude-code"), path.join(root, "CLAUDE.md"));
});

test("applyInstructions creates, leaves, updates and removes; a file it emptied is deleted", () => {
  const root = scratch();
  const file = path.join(root, "CLAUDE.md");
  const opts = { client: "claude-code", mode: "code" };
  assert.deepEqual(applyInstructions(root, opts), { file, action: "written" });
  assert.equal(fs.readFileSync(file, "utf8"), `${instructionBlock("code")}\n`);
  assert.equal(applyInstructions(root, opts).action, "unchanged");
  assert.equal(applyInstructions(root, { ...opts, mode: "both" }).action, "updated");
  assert.equal(fs.readFileSync(file, "utf8"), `${instructionBlock("both")}\n`);
  assert.equal(applyInstructions(root, { ...opts, remove: true }).action, "removed");
  assert.equal(fs.existsSync(file), false);
  assert.equal(applyInstructions(root, { ...opts, remove: true }).action, "absent");

  fs.writeFileSync(file, "# House rules\n\nUse tabs.\n");
  applyInstructions(root, opts);
  assert.equal(fs.readFileSync(file, "utf8"), `# House rules\n\nUse tabs.\n\n${instructionBlock("code")}\n`);
  applyInstructions(root, { ...opts, remove: true });
  assert.equal(fs.readFileSync(file, "utf8"), "# House rules\n\nUse tabs.\n");
});

test("setupMode: the environment's mode, else the one the last session saved, else both", () => {
  assert.equal(setupMode({}, ""), "both");
  assert.equal(setupMode({}, "code"), "code");
  assert.equal(setupMode({ LOOM_MODE: "memory" }, "code"), "memory");
  assert.equal(setupMode({ CLAUDE_PLUGIN_OPTION_MODE: "code", LOOM_MODE: "memory" }, ""), "code");
});

test("setupNotice: one line for a checkout without the current block, once until the marker is swept", () => {
  const root = scratch();
  const tmp = scratch();
  const opts = { client: "claude-code", mode: "both", tmp };
  const first = setupNotice(root, opts);
  assert.match(first, /^Loom: .*CLAUDE\.md has no Loom instruction block/);
  assert.match(first, /the loom-setup skill writes it\. Tell the user once\.$/);
  assert.doesNotMatch(first, /\n/);
  assert.equal(setupNotice(root, opts), "", "said once");
  assert.equal(fs.existsSync(path.join(root, "CLAUDE.md")), false, "the notice writes nothing to the repository");

  const other = scratch();
  applyInstructions(other, { client: "claude-code", mode: "code" });
  assert.match(setupNotice(other, opts), /for another mode or an older plugin; the loom-setup skill updates it/);
  const done = scratch();
  applyInstructions(done, { client: "claude-code", mode: "both" });
  assert.equal(setupNotice(done, opts), "");
  assert.equal(setupNotice("", opts), "", "outside a checkout");
});

function setup(cwd, args = [], env = {}, home = scratch()) {
  const script = fileURLToPath(new URL("../bin/loom-setup.mjs", import.meta.url));
  return spawnSync(process.execPath, [script, ...args], {
    cwd,
    encoding: "utf8",
    env: hostEnv({ PATH: process.env.PATH, HOME: home, TMPDIR: home, ...env }),
  });
}

test("loom-setup: writes at the checkout's root, is idempotent, follows the mode and removes", () => {
  const root = fs.realpathSync(scratch());
  execFileSync("git", ["init", "-q"], { cwd: root });
  fs.mkdirSync(path.join(root, "src"));
  const file = path.join(root, "CLAUDE.md");

  const wrote = setup(path.join(root, "src"), [], { LOOM_MODE: "code" });
  assert.equal(wrote.status, 0, wrote.stderr);
  assert.match(wrote.stdout, /^loom: wrote the Loom block to .*CLAUDE\.md \(mode code\)\n$/);
  assert.equal(fs.readFileSync(file, "utf8"), `${instructionBlock("code")}\n`);
  assert.match(setup(root, [], { LOOM_MODE: "code" }).stdout, /already current/);
  assert.equal(fs.readFileSync(file, "utf8"), `${instructionBlock("code")}\n`);

  assert.match(setup(root).stdout, /updated the Loom block in .* \(mode both\)/);
  assert.equal(fs.readFileSync(file, "utf8"), `${instructionBlock("both")}\n`);

  assert.match(setup(root, ["--remove"]).stdout, /removed the Loom block from/);
  assert.equal(fs.existsSync(file), false);
  assert.match(setup(root, ["--remove"]).stdout, /no Loom block in/);

  const bad = setup(root, ["--force"]);
  assert.equal(bad.status, 2);
  assert.match(bad.stderr, /usage: loom-setup\.mjs \[--remove\]/);
});

test("loom-setup writes for the mode the last session's hook saved when its shell names none", () => {
  const root = fs.realpathSync(scratch());
  execFileSync("git", ["init", "-q"], { cwd: root });
  const home = scratch();
  // Claude Code gives the `mode` option to hooks, not to the shell a skill's command runs in.
  saveInstall({ CLAUDE_PLUGIN_ROOT: "/plugin", CLAUDE_PLUGIN_OPTION_MODE: "code" }, { tmp: home });
  assert.match(setup(root, [], {}, home).stdout, /\(mode code\)/);
  assert.equal(fs.readFileSync(path.join(root, "CLAUDE.md"), "utf8"), `${instructionBlock("code")}\n`);
});

test("the integration page shows the block setup writes", () => {
  const page = fileURLToPath(new URL("../../../docs/features/integrations/claude-code.md", import.meta.url));
  assert.ok(fs.readFileSync(page, "utf8").includes(instructionBlock("both")));
});

test("loom-setup under the Codex plugin writes AGENTS.md", () => {
  const root = fs.realpathSync(scratch());
  execFileSync("git", ["init", "-q"], { cwd: root });
  const script = fileURLToPath(new URL("../../codex-plugin/bin/loom-setup.mjs", import.meta.url));
  const home = scratch();
  const r = spawnSync(process.execPath, [script], {
    cwd: root,
    encoding: "utf8",
    env: hostEnv({ PATH: process.env.PATH, HOME: home, TMPDIR: home, LOOM_MODE: "memory" }),
  });
  assert.equal(r.status, 0, r.stderr);
  assert.equal(fs.readFileSync(path.join(root, "AGENTS.md"), "utf8"), `${instructionBlock("memory")}\n`);
  assert.equal(fs.existsSync(path.join(root, "CLAUDE.md")), false);
});

test("the status check warns about a checkout without the current block and passes with it", async () => {
  const fetchImpl = async () => ({ status: 503, json: async () => ({}) });
  const base = { serverUrl: "http://127.0.0.1:9", token: "", scope: {}, fetchImpl, tempDirectory: scratch() };
  const line = async (instructions) =>
    (await clientStatus({ ...base, instructions })).checks.find((c) => c.name === "instructions");
  assert.equal(await line(undefined), undefined, "outside a checkout: no line");
  assert.deepEqual(await line({ file: "/r/CLAUDE.md", state: "current" }), {
    name: "instructions",
    grade: "PASS",
    detail: "/r/CLAUDE.md holds the Loom instruction block",
  });
  const missing = await line({ file: "/r/CLAUDE.md", state: "missing" });
  assert.equal(missing.grade, "WARN");
  assert.match(missing.detail, /has no Loom instruction block, so the agent rarely calls Loom's tools here/);
  assert.equal((await line({ file: "/r/AGENTS.md", state: "outdated" })).grade, "WARN");
});
