import "./temp-home.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const here = path.dirname(fileURLToPath(import.meta.url));
const skill = fs.readFileSync(path.join(here, "..", "skills", "loom-code", "SKILL.md"), "utf8");

test("Claude can load the code guidance without a manual slash command", () => {
  const frontmatter = skill.split("---")[1];
  assert.doesNotMatch(frontmatter, /^disable-model-invocation:\s*true\s*$/m);
});

test("Claude can discover general Loom routing when the needed capability is unclear", () => {
  const mentor = fs.readFileSync(path.join(here, "..", "skills", "loom-mentor", "SKILL.md"), "utf8");
  const frontmatter = mentor.split("---")[1];
  assert.doesNotMatch(frontmatter, /^disable-model-invocation:\s*true\s*$/m);
  // The description is what a session reads before it loads the skill.
  for (const purpose of ["documents", "issues", "tasks", "records"]) {
    assert.ok(frontmatter.includes(purpose), purpose);
  }
  for (const purpose of ["decisions", "procedures"]) assert.ok(mentor.includes(purpose), purpose);
  assert.match(mentor, /fitting listed tool directly/);
  assert.match(mentor, /reuse sufficient context/);
  assert.match(mentor, /Writes require the user's intent and permission/);
});

test("automatic code guidance defers to LOCAL-FIRST sessions", () => {
  const frontmatter = skill.split("---")[1];
  assert.match(frontmatter, /NOT for LOCAL-FIRST sessions/);
  assert.match(skill, /primer says LOCAL-FIRST, use local grep\/Read/);
  assert.match(skill, /Use Loom only when asked about upstream/);
});

test("the loom-code skill stays short and names the MCP tools; the tables live in reference.md", () => {
  // Codex loads a skill by reading SKILL.md whole (`sed -n 1,240p`): a
  // definition question can pay ~2,400 tokens for the file before the one
  // loom_code_symbol call. Claude Code pays it on
  // invocation too. Keep the short form short.
  assert.ok(skill.length <= 4200, `SKILL.md is ${skill.length} chars`);
  assert.ok(skill.split("\n").length <= 70, "SKILL.md is over 70 lines");
  for (const tool of [
    "loom_code_symbol",
    "loom_code_callers",
    "loom_code_search",
    "loom_code_grep",
    "loom_code_outline",
    "loom_code_enclosing",
    "loom_code_ask",
    "loom_code_context_pack",
  ]) {
    assert.ok(skill.includes(tool), `SKILL.md names ${tool}`);
  }
  assert.match(skill, /reference\.md/);
  assert.ok(fs.existsSync(path.join(here, "..", "skills", "loom-code", "reference.md")));
  assert.match(skill, /^---\nname: loom-code\n/, "frontmatter first");
});

test("every plugin skill's SKILL.md stays under the size a host reads whole; long ones carry a reference.md", () => {
  // Codex loads a skill by reading SKILL.md in full: a long loom-mentor skill
  // costs ~4,000 tokens on a single duplicate-check question.
  const caps = {
    "loom-code": 4200,
    "loom-mentor": 4800,
    "loom-memory": 5200,
    "loom-status": 4200,
    "improve-loom-for-my-repo": 4200,
    "loom-optimize": 9000,
    "loom-session": 4200,
    "loom-setup": 2000,
  };
  for (const [name, cap] of Object.entries(caps)) {
    const dir = path.join(here, "..", "skills", name);
    const text = fs.readFileSync(path.join(dir, "SKILL.md"), "utf8");
    assert.ok(text.length <= cap, `${name}/SKILL.md is ${text.length} chars (cap ${cap})`);
    assert.match(text, /^---\nname: /, `${name}: frontmatter first`);
    if (["loom-code", "loom-mentor", "loom-memory"].includes(name)) {
      assert.ok(fs.existsSync(path.join(dir, "reference.md")), `${name} has a reference.md`);
      assert.match(text, /reference\.md/, `${name} points at its reference`);
    }
  }
  const mentor = fs.readFileSync(path.join(here, "..", "skills", "loom-mentor", "SKILL.md"), "utf8");
  for (const tool of [
    "loom_tracker_duplicate_check",
    "loom_tracker_similar",
    "loom_code_bisect_candidates",
    "loom_code_pr_check",
  ]) {
    assert.ok(mentor.includes(tool), `mentor names ${tool}`);
  }
  assert.match(mentor, /toolset=tracker/);
});

test("the skill listing stays within its bytes: three listed skills, one short line each", () => {
  // The client puts every listed skill's description in the first request of
  // every session, whether or not the skill is used, and has no way to list a
  // plugin's skill in one mode only: a session in code mode reads the memory
  // skill's line too. So each description is one short line, and detail
  // belongs in the body, which loads on use.
  const root = path.join(here, "..", "skills");
  const listed = {};
  for (const name of fs.readdirSync(root)) {
    const frontmatter = fs.readFileSync(path.join(root, name, "SKILL.md"), "utf8").split("\n---\n")[0];
    if (/^disable-model-invocation:\s*true\s*$/m.test(frontmatter)) continue;
    const folded = frontmatter.match(/^description: >\n((?: {2}.*\n?)+)/m);
    assert.ok(folded, `${name}: a folded description`);
    listed[name] = folded[1].trim().replace(/\s*\n\s*/g, " ");
  }
  assert.deepEqual(Object.keys(listed).sort(), ["loom-code", "loom-memory", "loom-mentor"]);
  for (const [name, text] of Object.entries(listed)) {
    const bytes = Buffer.byteLength(text);
    assert.ok(bytes <= 100, `${name}: description is ${bytes} bytes (cap 100)`);
  }
  const total = Object.values(listed).reduce((a, text) => a + Buffer.byteLength(text), 0);
  assert.ok(total <= 280, `listed descriptions are ${total} bytes (cap 280)`);
  // The lines as the client writes them.
  const lines = Object.entries(listed).map(([name, text]) => `- loom:${name}: ${text}\n`);
  assert.ok(
    Buffer.byteLength(lines.join("")) <= 341,
    `the listing lines are ${Buffer.byteLength(lines.join(""))} bytes`,
  );
});
