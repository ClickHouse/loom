// The tool trim (lib/tool-trim.mjs, hooks/loom-tool-trim.mjs): which built-in
// tools a repository's sessions called, read from their transcripts, and the
// names Loom keeps in the deny list of a project's local settings file.
import "./temp-home.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import { execFileSync, spawnSync } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

import { assertMode, hostEnv } from "./host-env.mjs";
import { repoIdentity } from "../lib/loom-client.mjs";
import {
  applyDeny,
  CANDIDATES,
  collect,
  denyFor,
  merge,
  readSession,
  savingMissing,
  SESSIONS,
  toolTrimOn,
  trimAtStart,
  trimAtStop,
  trimLine,
  withdraw,
} from "../lib/tool-trim.mjs";
import { readSessionState, sessionStatePath } from "../lib/tmp-state.mjs";

// The person's own git settings may ignore the file everywhere: the checkouts
// here are read with the test home's, which has none.
delete process.env.XDG_CONFIG_HOME;

const HOOK = fileURLToPath(new URL("../hooks/loom-tool-trim.mjs", import.meta.url));
const WITHOUT = (...names) => CANDIDATES.filter((name) => !names.includes(name));

/** A folder of its own, removed after the test, as the file system names it. */
function folder(t) {
  const dir = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "loom-tool-trim-")));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  return dir;
}

/** A project folder and the record file of one test: `{ dir, file, settings }`. */
function project(t, { repo = false } = {}) {
  const dir = folder(t);
  if (repo) git(dir, "init", "-q");
  return {
    dir,
    file: path.join(folder(t), "tool-trim.json"),
    settings: path.join(dir, ".claude", "settings.local.json"),
  };
}

const git = (cwd, ...args) =>
  execFileSync("git", ["-c", "user.name=t", "-c", "user.email=t@example.com", ...args], { cwd, encoding: "utf8" });
const readJson = (file) => JSON.parse(fs.readFileSync(file, "utf8"));
const writeJson = (file, value) => {
  fs.mkdirSync(path.dirname(file), { recursive: true });
  fs.writeFileSync(file, `${JSON.stringify(value, null, 2)}\n`);
};
const denyOf = (settings) => readJson(settings).permissions.deny;

/** A session's record as a Stop reads it: it called `called` and some other tool. */
const session = (called = [], extra = {}) => ({ called, any: true, first: 17093, version: "2.1.332", ...extra });

/** `count` sessions of repository `r`, each stopping once in the project. */
function stops(p, count, called = [], extra = {}, from = 1) {
  for (let i = from; i < from + count; i++) trimAtStop(p.dir, "r", `s${i}`, session(called, extra), { file: p.file });
}

const USAGE = { input_tokens: 3, cache_creation_input_tokens: 9000, cache_read_input_tokens: 8090, output_tokens: 40 };
/** One assistant line of a transcript that calls `tools`. */
const assistant = (tools, extra = {}) =>
  JSON.stringify({
    type: "assistant",
    isSidechain: false,
    version: "2.1.332",
    message: { content: tools.map((name) => ({ type: "tool_use", name, input: {} })), usage: USAGE },
    ...extra,
  });

test("the option turns the trim on, and the variable outranks it", () => {
  assert.equal(toolTrimOn({}), false);
  assert.equal(toolTrimOn({ CLAUDE_PLUGIN_OPTION_TOOL_TRIM: "true" }), true);
  assert.equal(toolTrimOn({ LOOM_TOOL_TRIM: "on" }), true);
  assert.equal(toolTrimOn({ CLAUDE_PLUGIN_OPTION_TOOL_TRIM: "true", LOOM_TOOL_TRIM: "off" }), false);
  assert.equal(toolTrimOn({ CLAUDE_PLUGIN_OPTION_TOOL_TRIM: "false", LOOM_TOOL_TRIM: "1" }), true);
});

test("a transcript's main-thread tool calls, its first request's size and its client version are collected", () => {
  const lines = [
    { type: "user", version: "2.1.330", message: { content: "fix it" } },
    // No tokens: a line the client wrote without a request.
    JSON.parse(assistant([], { message: { content: [{ type: "text", text: "x" }], usage: { input_tokens: 0 } } })),
    JSON.parse(assistant(["Read", "Task"])),
    // A subagent's calls belong to its own transcript.
    JSON.parse(assistant(["Skill"], { isSidechain: true })),
    JSON.parse(assistant(["CronList"], { message: { content: [{ type: "tool_use", name: "CronList" }] } })),
    null,
    "text",
  ];
  const got = collect(lines);
  // A call recorded as Task is the Agent tool's.
  assert.deepEqual(got, { called: ["Agent", "CronList"], any: true, first: 17093, version: "2.1.332" });
  // A later Stop adds to what the session kept, and the first request stays the first.
  const later = collect([JSON.parse(assistant(["Agent", "NotebookEdit"], { version: "2.1.340" }))], got);
  assert.deepEqual(later, {
    called: ["Agent", "CronList", "NotebookEdit"],
    any: true,
    first: 17093,
    version: "2.1.340",
  });
  // Text alone calls no tool.
  assert.equal(collect([JSON.parse(assistant([]))]).any, false);
});

test("a Stop reads the transcript from the offset the last one kept, and never a line still being written", (t) => {
  const tmp = folder(t);
  const transcript = path.join(tmp, "session.jsonl");
  const head = `${assistant(["CronCreate"])}\n${assistant(["Bash"])}\n`;
  fs.writeFileSync(transcript, `${head}${assistant(["Workflow"]).slice(0, -8)}`);
  const first = readSession(transcript, "s", { tmp });
  assert.deepEqual(first.called, ["CronCreate"]);
  assert.equal(first.offset, Buffer.byteLength(head));
  assert.deepEqual(readSessionState("tool-trim", "s", { tmp }), first);
  assertMode(sessionStatePath("tool-trim", "s", { tmp }), 0o600);
  // The bytes already read change under the cursor, and the cut line is completed.
  const text = fs.readFileSync(transcript, "utf8").replace("CronCreate", "CronDelete");
  fs.writeFileSync(transcript, `${text}${assistant(["Workflow"]).slice(-8)}\n${assistant(["Skill"])}\n`);
  const second = readSession(transcript, "s", { tmp });
  assert.deepEqual(second.called, ["CronCreate", "Workflow", "Skill"]);
  assert.equal(second.offset, fs.statSync(transcript).size);
  // Nothing new: the record stands.
  assert.deepEqual(readSession(transcript, "s", { tmp }), second);
  // No transcript reads as a session that called nothing.
  assert.deepEqual(readSession(path.join(tmp, "none.jsonl"), "other", { tmp }), {
    called: [],
    any: false,
    first: 0,
    version: "",
    offset: 0,
  });
});

test("names go in once five sessions that called a tool are recorded: the candidates none of them called", (t) => {
  const p = project(t);
  assert.deepEqual(denyFor(Array(SESSIONS - 1).fill(session())), []);
  stops(p, 4, ["Agent"]);
  // One session's later Stops are one session, and a session that called no tool is none.
  stops(p, 1, ["Agent", "NotebookEdit"], {}, 4);
  trimAtStop(p.dir, "r", "idle", { called: [], any: false, first: 17093, version: "2.1.332" }, { file: p.file });
  assert.equal(fs.existsSync(p.settings), false);
  // Another repository's sessions do not count for this one.
  trimAtStop(p.dir, "other", "s9", session(), { file: p.file });
  assert.equal(fs.existsSync(p.settings), false);
  stops(p, 1, ["CronList"], {}, 5);
  assert.deepEqual(readJson(p.settings), { permissions: { deny: WITHOUT("Agent", "NotebookEdit", "CronList") } });
  assertMode(p.settings, 0o600);
  const state = readJson(p.file);
  assert.deepEqual(state.projects[p.dir], { added: WITHOUT("Agent", "NotebookEdit", "CronList"), taken: [] });
  assert.deepEqual(
    state.repos.r.sessions.map((s) => s.id),
    ["s1", "s2", "s3", "s4", "s5"],
  );
  assertMode(p.file, 0o600);
  // The sixth session pushes the first out: only the last five decide.
  stops(p, 1, [], {}, 6);
  assert.deepEqual(
    readJson(p.file).repos.r.sessions.map((s) => s.id),
    ["s2", "s3", "s4", "s5", "s6"],
  );
});

test("Skill is denied only in a list that holds Workflow", (t) => {
  // A session called Workflow: it stays listed, and Skill with it.
  const called = project(t);
  stops(called, 5, ["Workflow"]);
  assert.deepEqual(denyOf(called.settings), WITHOUT("Workflow", "Skill"));
  // Neither was called: both go.
  const neither = project(t);
  stops(neither, 5);
  assert.deepEqual(denyOf(neither.settings), CANDIDATES);
  // The person takes Workflow back: Loom's Skill leaves with it, and is not taken back.
  writeJson(neither.settings, { permissions: { deny: WITHOUT("Workflow") } });
  stops(neither, 1, [], {}, 6);
  assert.deepEqual(denyOf(neither.settings), WITHOUT("Workflow", "Skill"));
  assert.deepEqual(readJson(neither.file).projects[neither.dir], {
    added: WITHOUT("Workflow", "Skill"),
    taken: ["Workflow"],
  });
  // The person's own Workflow entry holds Skill in as well as Loom's does.
  assert.deepEqual(merge(["Workflow"], ["Skill", "Agent"], {}).deny, ["Workflow", "Skill", "Agent"]);
  assert.deepEqual(merge([], ["Skill", "Agent"], {}).deny, ["Agent"]);
  // Loom's Workflow leaves (a session called it): its Skill leaves too.
  const left = merge(["Workflow", "Skill"], ["Skill"], { added: ["Workflow", "Skill"] });
  assert.deepEqual(left, { deny: [], added: [], taken: [] });
});

test("the merge keeps every key and entry the person wrote, and records only the names Loom added", (t) => {
  const p = project(t);
  const own = {
    model: "opus",
    permissions: { allow: ["Bash(ls *)"], deny: ["Bash(rm *)", "NotebookEdit"], defaultMode: "plan" },
    env: { A: "1" },
  };
  writeJson(p.settings, own);
  fs.chmodSync(p.settings, 0o644);
  stops(p, 5, ["Workflow"]);
  // The person's file keeps its mode.
  assertMode(p.settings, 0o644);
  const added = WITHOUT("Workflow", "Skill", "NotebookEdit");
  assert.deepEqual(readJson(p.settings), {
    ...own,
    permissions: { ...own.permissions, deny: ["Bash(rm *)", "NotebookEdit", ...added] },
  });
  assert.deepEqual(Object.keys(readJson(p.settings)), ["model", "permissions", "env"]);
  // NotebookEdit was the person's before: it is not Loom's to remove.
  assert.deepEqual(readJson(p.file).projects[p.dir], { added, taken: [] });
  // A Stop that changes nothing leaves the file's bytes alone.
  const bytes = fs.readFileSync(p.settings, "utf8");
  stops(p, 1, ["Workflow"], {}, 6);
  assert.equal(fs.readFileSync(p.settings, "utf8"), bytes);
});

test("a file that is tracked by git, is a symlink or does not hold a JSON object is left alone", (t) => {
  const tracked = project(t, { repo: true });
  writeJson(tracked.settings, { permissions: { deny: [] } });
  git(tracked.dir, "add", ".claude/settings.local.json");
  const before = fs.readFileSync(tracked.settings, "utf8");
  stops(tracked, 5);
  assert.equal(fs.readFileSync(tracked.settings, "utf8"), before);
  assert.equal(readJson(tracked.file).projects[tracked.dir], undefined);
  assert.equal(fs.readFileSync(path.join(tracked.dir, ".git", "info", "exclude"), "utf8").includes(".claude"), false);

  for (const text of [
    "[]",
    '"deny"',
    "null",
    "{ not json",
    '{"permissions": "all"}',
    '{"permissions": {"deny": {}}}',
  ]) {
    const p = project(t);
    fs.mkdirSync(path.dirname(p.settings));
    fs.writeFileSync(p.settings, text);
    stops(p, 5);
    assert.equal(fs.readFileSync(p.settings, "utf8"), text, text);
    assert.equal(readJson(p.file).projects[p.dir], undefined, text);
  }

  if (process.platform !== "win32") {
    const p = project(t);
    const target = path.join(folder(t), "shared.json");
    writeJson(target, {});
    fs.mkdirSync(path.dirname(p.settings));
    fs.symlinkSync(target, p.settings);
    stops(p, 5);
    assert.equal(fs.lstatSync(p.settings).isSymbolicLink(), true);
    assert.deepEqual(readJson(target), {});
  }

  // A project folder that is gone is not made again.
  const gone = path.join(folder(t), "removed");
  assert.deepEqual(applyDeny(gone, ["Agent"], {}), {});
  assert.equal(fs.existsSync(gone), false);
});

test("in a work tree the file's path goes to the repository's info/exclude, once, unless git ignores it already", (t) => {
  const p = project(t, { repo: true });
  const exclude = path.join(p.dir, ".git", "info", "exclude");
  fs.mkdirSync(path.dirname(exclude), { recursive: true });
  fs.writeFileSync(exclude, "# local\n*.swp");
  stops(p, 5, ["Agent"]);
  assert.deepEqual(denyOf(p.settings), WITHOUT("Agent"));
  assert.equal(fs.readFileSync(exclude, "utf8"), "# local\n*.swp\n/.claude/settings.local.json\n");
  assert.equal(git(p.dir, "status", "--porcelain"), "");
  // A later change of the list adds no second line.
  stops(p, 5, [], {}, 6);
  assert.deepEqual(denyOf(p.settings), [...WITHOUT("Agent"), "Agent"]);
  assert.equal(fs.readFileSync(exclude, "utf8"), "# local\n*.swp\n/.claude/settings.local.json\n");

  // A project in a folder of the work tree: the pattern is read from the root.
  const nested = project(t, { repo: true });
  const inner = { ...nested, dir: path.join(nested.dir, "apps", "web") };
  fs.mkdirSync(inner.dir, { recursive: true });
  stops(inner, 5);
  assert.match(
    fs.readFileSync(path.join(nested.dir, ".git", "info", "exclude"), "utf8"),
    /(^|\n)\/apps\/web\/\.claude\/settings\.local\.json\n$/,
  );
  assert.equal(git(nested.dir, "status", "--porcelain"), "");

  // A linked worktree's exclude file is the repository's, in the common directory.
  const main = project(t, { repo: true });
  git(main.dir, "commit", "-q", "--allow-empty", "-m", "start");
  const linked = { ...main, dir: path.join(folder(t), "linked") };
  git(main.dir, "worktree", "add", "-q", linked.dir);
  stops(linked, 5);
  assert.deepEqual(denyOf(path.join(linked.dir, ".claude", "settings.local.json")), CANDIDATES);
  assert.match(
    fs.readFileSync(path.join(main.dir, ".git", "info", "exclude"), "utf8"),
    /\n\/\.claude\/settings\.local\.json\n$/,
  );
  assert.equal(git(linked.dir, "status", "--porcelain"), "");

  // Ignored already: no line.
  const ignored = project(t, { repo: true });
  fs.writeFileSync(path.join(ignored.dir, ".gitignore"), ".claude/\n");
  const untouched = path.join(ignored.dir, ".git", "info", "exclude");
  const was = fs.existsSync(untouched) ? fs.readFileSync(untouched, "utf8") : null;
  stops(ignored, 5);
  assert.deepEqual(denyOf(ignored.settings), CANDIDATES);
  assert.equal(fs.existsSync(untouched) ? fs.readFileSync(untouched, "utf8") : null, was);
});

test("a name the person took back is never added again in that project; a file that is gone is written again", (t) => {
  const p = project(t);
  stops(p, 5);
  writeJson(p.settings, { permissions: { deny: WITHOUT("Agent", "CronList") } });
  stops(p, 1, [], {}, 6);
  assert.deepEqual(denyOf(p.settings), WITHOUT("Agent", "CronList"));
  assert.deepEqual(readJson(p.file).projects[p.dir], {
    added: WITHOUT("Agent", "CronList"),
    taken: ["Agent", "CronList"],
  });
  // Not after the option went off and on again either.
  withdraw(p.dir, { file: p.file });
  assert.deepEqual(denyOf(p.settings), []);
  assert.deepEqual(readJson(p.file).projects[p.dir], { added: [], taken: ["Agent", "CronList"] });
  stops(p, 1, [], {}, 7);
  assert.deepEqual(denyOf(p.settings), WITHOUT("Agent", "CronList"));
  // The file removed with the checkout's untracked files took no name back.
  fs.rmSync(p.settings);
  stops(p, 1, [], {}, 8);
  assert.deepEqual(denyOf(p.settings), WITHOUT("Agent", "CronList"));
  assert.deepEqual(readJson(p.file).projects[p.dir].taken, ["Agent", "CronList"]);
  // Another project of the repository has its own record.
  const other = { ...p, dir: folder(t) };
  stops(other, 1, [], {}, 9);
  assert.deepEqual(denyOf(path.join(other.dir, ".claude", "settings.local.json")), CANDIDATES);
});

test("a name Loom added leaves when a later session calls the tool anyway", (t) => {
  const p = project(t);
  writeJson(p.settings, { permissions: { deny: ["CronList"] } });
  stops(p, 5);
  // A session of another checkout of the repository, which lists the tools.
  stops(p, 1, ["Agent", "CronList"], {}, 6);
  // CronList was the person's entry and stays.
  assert.deepEqual(denyOf(p.settings), ["CronList", ...WITHOUT("CronList", "Agent")]);
  assert.deepEqual(readJson(p.file).projects[p.dir], { added: WITHOUT("CronList", "Agent"), taken: [] });
});

test("names that do not make the first request 1,000 tokens smaller are withdrawn until the client's version changes", (t) => {
  const whole = { trimmed: false };
  // Three sessions that started with the names, 8,859 tokens smaller: they stay.
  const saved = project(t);
  stops(saved, 5, [], whole);
  stops(saved, 3, [], { trimmed: true, first: 8234 }, 6);
  assert.deepEqual(denyOf(saved.settings), CANDIDATES);
  assert.equal(readJson(saved.file).repos.r.failed, undefined);

  const p = project(t);
  writeJson(p.settings, { permissions: { deny: ["Bash(rm *)"] } });
  stops(p, 5, [], whole);
  assert.deepEqual(denyOf(p.settings), ["Bash(rm *)", ...CANDIDATES]);
  // Two are not enough to judge, and a session whose start was not seen counts on neither side.
  stops(p, 2, [], { trimmed: true, first: 16500 }, 6);
  stops(p, 1, [], { first: 16500 }, 8);
  assert.deepEqual(denyOf(p.settings), ["Bash(rm *)", ...CANDIDATES]);
  // The third: the median is 593 tokens below the sessions without them.
  stops(p, 1, [], { trimmed: true, first: 16500 }, 9);
  assert.deepEqual(denyOf(p.settings), ["Bash(rm *)"]);
  assert.equal(readJson(p.file).repos.r.failed, "2.1.332");
  assert.equal(readJson(p.file).projects[p.dir], undefined);
  // No new try on that version, in this project or another of the repository.
  stops(p, 2, [], whole, 10);
  assert.deepEqual(denyOf(p.settings), ["Bash(rm *)"]);
  const other = { ...p, dir: folder(t) };
  stops(other, 1, [], whole, 12);
  assert.equal(fs.existsSync(path.join(other.dir, ".claude", "settings.local.json")), false);
  // A transcript that names another version: the names go in again.
  stops(p, 1, [], { ...whole, version: "2.1.340" }, 13);
  assert.deepEqual(denyOf(p.settings), ["Bash(rm *)", ...CANDIDATES]);
  assert.equal(readJson(p.file).repos.r.failed, undefined);

  // The rule itself: three sessions of this version against the median of those without.
  const rows = (firsts, extra) => firsts.map((first) => ({ first, version: "2.1.332", ...extra }));
  const base = rows([17000, 17200], { trimmed: false });
  assert.equal(savingMissing([...base, ...rows([16300, 9000, 16200], { trimmed: true })], "2.1.332"), true);
  assert.equal(savingMissing([...base, ...rows([16300, 9000, 8000], { trimmed: true })], "2.1.332"), false);
  assert.equal(savingMissing([...base, ...rows([16300, 16200], { trimmed: true })], "2.1.332"), false);
  assert.equal(savingMissing(rows([16300, 16200, 16100], { trimmed: true }), "2.1.332"), false);
  assert.equal(savingMissing([...base, ...rows([16300, 16200, 16100], { trimmed: true })], "2.1.340"), false);
});

test("with the option off Loom's names leave the file at the next Stop, and nothing else does", (t) => {
  const p = project(t);
  writeJson(p.settings, { model: "opus", permissions: { allow: ["Read"], deny: ["Bash(rm *)", "Agent"] } });
  stops(p, 5);
  assert.equal(denyOf(p.settings).length, 1 + CANDIDATES.length);
  withdraw(p.dir, { file: p.file });
  assert.deepEqual(readJson(p.settings), {
    model: "opus",
    permissions: { allow: ["Read"], deny: ["Bash(rm *)", "Agent"] },
  });
  const state = readJson(p.file);
  assert.equal(state.projects[p.dir], undefined);
  // The sessions stay recorded for the day the option is turned on again.
  assert.equal(state.repos.r.sessions.length, 5);
  // Nothing recorded: the file is not read and not written.
  const bytes = fs.readFileSync(p.settings, "utf8");
  withdraw(p.dir, { file: p.file });
  assert.equal(fs.readFileSync(p.settings, "utf8"), bytes);
  // A file that cannot be edited any more still clears the record.
  const broken = project(t);
  stops(broken, 5);
  fs.writeFileSync(broken.settings, "{ not json");
  withdraw(broken.dir, { file: broken.file });
  assert.equal(readJson(broken.file).projects[broken.dir], undefined);
  assert.equal(fs.readFileSync(broken.settings, "utf8"), "{ not json");
});

test("a session's start names the tools left out in one line and keeps whether it started with them", (t) => {
  const p = project(t);
  const tmp = folder(t);
  const start = (payload, env = {}) => trimAtStart({ cwd: p.dir, ...payload }, { env, file: p.file, tmp });
  const kept = (id) =>
    fs.existsSync(sessionStatePath("tool-trim", id, { tmp })) && readSessionState("tool-trim", id, { tmp });
  // Nothing in place and the option off: nothing is read into the session and nothing kept.
  assert.deepEqual(start({ session_id: "a", source: "startup" }), []);
  assert.equal(kept("a"), false);
  assert.equal(trimLine([]), "");
  // The option on: the session is known to have started without the names.
  assert.deepEqual(start({ session_id: "b", source: "startup" }, { LOOM_TOOL_TRIM: "on" }), []);
  assert.deepEqual(kept("b"), { trimmed: false });

  stops(p, 5, WITHOUT("Agent", "CronList"));
  // The client's project folder outranks the payload's.
  const names = trimAtStart(
    { cwd: os.tmpdir(), session_id: "c", source: "startup" },
    { env: { CLAUDE_PROJECT_DIR: p.dir }, file: p.file, tmp },
  );
  assert.deepEqual(names, ["Agent", "CronList"]);
  assert.deepEqual(kept("c"), { trimmed: true });
  const line = trimLine(names);
  assert.equal(
    line,
    "Loom: sessions started here leave out the tools Agent, CronList, which this repository's recent sessions did " +
      "not call. Turning `tool_trim` off, or removing a name from `permissions.deny` in " +
      "`.claude/settings.local.json`, brings one back from the next session.",
  );
  assert.equal(line.includes("\n"), false);
  // A resumed, cleared or compacted session's first request may be older than the file.
  for (const source of ["resume", "clear", "compact", undefined]) {
    assert.deepEqual(start({ session_id: `d-${source}`, source }), ["Agent", "CronList"]);
    assert.equal(kept(`d-${source}`), false, String(source));
  }
  // A name the person removed is not left out any more.
  writeJson(p.settings, { permissions: { deny: ["CronList"] } });
  assert.deepEqual(start({}), ["CronList"]);
  fs.rmSync(p.settings);
  assert.deepEqual(start({}), []);
  // The session's own record survives its Stops.
  const transcript = path.join(tmp, "c.jsonl");
  fs.writeFileSync(transcript, `${assistant(["Read"])}\n`);
  assert.equal(readSession(transcript, "c", { tmp }).trimmed, true);
});

/** Run the Stop recorder as the launcher's process does, on `payload`. */
function stop(payload, env, client) {
  return spawnSync(process.execPath, [HOOK, "Stop", ...(client ? [client] : [])], {
    input: JSON.stringify({ hook_event_name: "Stop", ...payload }),
    encoding: "utf8",
    env: hostEnv({ PATH: process.env.PATH, ...env }),
  });
}

test("the Stop recorder edits the project's file with the option on, removes its names with it off, prints nothing and does nothing under Codex", (t) => {
  const home = folder(t);
  const dir = folder(t);
  git(dir, "init", "-q");
  git(dir, "remote", "add", "origin", "git@github.com:x/y.git");
  const settings = path.join(dir, ".claude", "settings.local.json");
  const env = { HOME: home, TMPDIR: home, CLAUDE_PROJECT_DIR: dir };
  const on = { ...env, CLAUDE_PLUGIN_OPTION_TOOL_TRIM: "true" };
  const run = (i, vars, client) => {
    const transcript = path.join(home, `s${i}.jsonl`);
    fs.writeFileSync(transcript, `${assistant(["Bash", "Agent"])}\n`);
    const r = stop({ session_id: `s${i}`, transcript_path: transcript, cwd: os.tmpdir() }, vars, client);
    assert.deepEqual({ code: r.status, stdout: r.stdout, stderr: r.stderr }, { code: 0, stdout: "", stderr: "" });
  };
  // Off, and under Codex: no record and no file.
  for (let i = 1; i <= 5; i++) run(i, env);
  for (let i = 1; i <= 5; i++) run(i, on, "codex");
  assert.equal(fs.existsSync(path.join(home, ".loom", "state", "tool-trim.json")), false);
  assert.equal(fs.existsSync(settings), false);
  for (let i = 1; i <= 4; i++) run(i, on);
  assert.equal(fs.existsSync(settings), false);
  run(5, on);
  assert.deepEqual(denyOf(settings), WITHOUT("Agent"));
  const state = path.join(home, ".loom", "state", "tool-trim.json");
  assertMode(state, 0o600);
  // The repository is the project's, by its remote, wherever the session's shell is.
  assert.deepEqual(Object.keys(readJson(state).repos), [repoIdentity("git@github.com:x/y.git").id]);
  assert.match(
    fs.readFileSync(path.join(dir, ".git", "info", "exclude"), "utf8"),
    /\n\/\.claude\/settings\.local\.json\n$/,
  );
  // Off for one session: the names leave.
  run(6, { ...on, LOOM_TOOL_TRIM: "off" });
  assert.deepEqual(denyOf(settings), []);
  assert.equal(readJson(state).projects[dir], undefined);
});
