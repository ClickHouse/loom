// The hooks' two opt-in switches. git_only: every hook both clients wire, run as a process
// outside a git working tree, sends nothing to the stub server and adds nothing. quiet_notices:
// the notices that report no problem stay unsaid, the others do not.
import "./temp-home.mjs";
import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import fs from "node:fs";
import http from "node:http";
import os from "node:os";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

import { compose, onceNotice } from "../lib/attention.mjs";
import { gitOnly, quietNotices, repoIdentity } from "../lib/loom-client.mjs";
import { codeBaseNotice } from "../lib/session-start.mjs";
import { GIT_ONLY_LINE } from "../lib/session-switches.mjs";
import { hostEnv } from "./host-env.mjs";
import { codexManifest, runHook, settled } from "./mode-session.mjs";
import { switchesShown } from "./shown-notices.mjs";

const PLUGIN = fileURLToPath(new URL("..", import.meta.url));
const ORIGIN = "https://github.com/example/app.git";
const claims = (o) => Buffer.from(JSON.stringify(o)).toString("base64url");
const TOKEN = `${claims({ alg: "none" })}.${claims({ org: "acme", namespaces: ["dev"], sub: "dev", jti: "d-1" })}.sig`;
const LISTED = {
  repo: "example/app",
  repo_key: "github.com/example/app",
  org: "acme",
  namespace: "dev",
  readable: true,
};

const readManifest = (file) => JSON.parse(fs.readFileSync(path.join(PLUGIN, file), "utf8"));
const CLIENTS = {
  "claude-code": readManifest("hooks/hooks.json"),
  codex: codexManifest(readManifest("../codex-plugin/hooks/hooks.json")),
};

async function stub(t, listed = [LISTED]) {
  const requests = [];
  const server = http.createServer((req, res) => {
    req.resume();
    req.on("end", () => {
      requests.push(req.url);
      res.writeHead(200, { "content-type": "application/json" });
      res.end(JSON.stringify(req.url === "/v1/code.repos" ? { repos: listed } : {}));
    });
  });
  await new Promise((done) => server.listen(0, "127.0.0.1", done));
  t.after(() => {
    server.closeAllConnections();
    server.close();
  });
  return { url: `http://127.0.0.1:${server.address().port}`, requests };
}

/** A home, a temp directory, a checkout with a subdirectory and a linked worktree, and a
 *  directory outside git. */
function sandbox(t, config = {}) {
  const dir = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "loom-switches-")));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true, maxRetries: 10, retryDelay: 200 }));
  const [home, tmp, repo, outside, nobin] = ["home", "tmp", "repo", "outside", "nobin"].map((n) => path.join(dir, n));
  for (const made of [path.join(home, ".loom"), tmp, path.join(repo, "src"), outside, nobin]) {
    fs.mkdirSync(made, { recursive: true });
  }
  const offers = { instructions_offer: { [repoIdentity(ORIGIN).id]: { off: true } } };
  fs.writeFileSync(path.join(home, ".loom", "config.json"), JSON.stringify({ ...offers, ...config }), { mode: 0o600 });
  switchesShown(home);
  const source = Array.from({ length: 900 }, (_, i) => `def f${i}():\n    return ${i}\n`).join("");
  for (const root of [repo, outside]) {
    fs.mkdirSync(path.join(root, "src"), { recursive: true });
    fs.writeFileSync(path.join(root, "src", "app.py"), source);
  }
  const git = (...args) => execFileSync("git", args, { cwd: repo, stdio: "ignore" });
  git("init", "-q", "-b", "main");
  git("remote", "add", "origin", ORIGIN);
  git("add", "-A");
  git("-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "-m", "base");
  const worktree = path.join(dir, "worktree");
  git("worktree", "add", "-q", worktree);
  return { home, tmp, repo, subdirectory: path.join(repo, "src"), worktree, outside, nobin };
}

function environment(box, server, client, extra = {}) {
  const endpoint = `${server.url}/mcp?schema_profile=plugin`;
  return hostEnv({
    PATH: process.env.PATH,
    HOME: box.home,
    TMPDIR: box.tmp,
    LOOM_BASE_URL: server.url,
    LOOM_API_KEY: TOKEN,
    ...(client === "claude-code" && { CLAUDE_PLUGIN_OPTION_SERVER_URL: endpoint }),
    ...extra,
  });
}

const TOOLS = ["Read", "Bash", "Edit", "AskUserQuestion", "mcp__loom__loom_code_rename_plan", "mcp__loom__loom_op"];
const INPUTS = {
  Read: { file_path: "src/app.py" },
  Bash: { command: "gh pr create --title t --body b && pytest -q" },
  Edit: { file_path: "src/app.py", old_string: "return 0", new_string: "return 1" },
};

function transcript(box, cwd) {
  const file = path.join(box.tmp, "..", "session.jsonl");
  const turn = (type, uuid, content) =>
    JSON.stringify({ type, uuid, cwd, timestamp: new Date().toISOString(), message: { role: type, content } });
  fs.writeFileSync(file, `${turn("user", "u1", "why does f1 fail")}\n${turn("assistant", "a1", "It returns 1.")}\n`);
  return file;
}

/** Every hook `client` wires, event by event, for a session in `cwd`. */
async function runEveryHook(box, server, client, cwd, extra) {
  const env = environment(box, server, client, extra);
  const file = transcript(box, cwd);
  const outputs = [];
  for (const [event, groups] of Object.entries(CLIENTS[client].hooks)) {
    const runs = groups.flatMap((group) => {
      const any = !group.matcher || group.matcher === "*";
      const tool = (!any && TOOLS.find((name) => new RegExp(`^(?:${group.matcher})$`).test(name))) || "Bash";
      const payload = JSON.stringify({
        session_id: "switches-1",
        cwd,
        hook_event_name: event,
        transcript_path: file,
        source: "startup",
        prompt: "why does the test of f1 in src/app.py fail with an assertion error",
        tool_name: tool,
        tool_input: INPUTS[tool] ?? {},
        tool_response: { stdout: "1 failed, 1 passed", stderr: "" },
        last_assistant_message: "It returns 1.",
      });
      return group.hooks.map((hook) => runHook(hook, PLUGIN, env, cwd, payload));
    });
    outputs.push(...(await Promise.all(runs)).map((output) => ({ ...output, event })));
  }
  await settled(box.tmp, () => server.requests.length);
  return outputs;
}

test("each switch is off unless the environment, the config file or the install option turns it on", () => {
  for (const [read, key] of [
    [gitOnly, "git_only"],
    [quietNotices, "quiet_notices"],
  ]) {
    const variable = `LOOM_${key.toUpperCase()}`;
    const option = `CLAUDE_PLUGIN_OPTION_${key.toUpperCase()}`;
    assert.equal(read({}, {}), false);
    assert.equal(read({ [variable]: "on" }, {}), true);
    assert.equal(read({}, { [key]: true }), true);
    assert.equal(read({ [option]: "true" }, {}), true);
    // Claude Code exports an option also when it holds its default.
    assert.equal(read({ [option]: "false" }, { [key]: true }), true);
    assert.equal(read({ [option]: "true" }, { [key]: false }), false);
    assert.equal(read({ [variable]: "off" }, { [key]: true }), false);
  }
});

for (const client of Object.keys(CLIENTS)) {
  test(`git_only: no hook of ${client} sends or adds anything outside git`, async (t) => {
    const server = await stub(t);
    const box = sandbox(t);
    const outputs = await runEveryHook(box, server, client, box.outside, { LOOM_GIT_ONLY: "on" });
    assert.deepEqual(server.requests, []);
    for (const { script, event, code, stdout } of outputs) {
      assert.equal(code, 0, `${script} ${event}`);
      assert.equal(stdout, "", `${script} ${event}`);
    }
  });
}

test("git_only off: the same hooks outside git do send", async (t) => {
  const server = await stub(t);
  const box = sandbox(t);
  await runEveryHook(box, server, "claude-code", box.outside);
  assert.ok(server.requests.includes("/v1/context.pack"), server.requests.join(" "));
});

for (const where of ["repo", "subdirectory", "worktree"]) {
  test(`git_only: a session in a checkout's ${where} is served`, async (t) => {
    const server = await stub(t);
    const box = sandbox(t);
    await runEveryHook(box, server, "claude-code", box[where], { LOOM_GIT_ONLY: "on" });
    assert.ok(server.requests.includes("/v1/context.pack"), server.requests.join(" "));
  });
}

for (const [name, config, extra] of [
  ["the config file", { git_only: true }, {}],
  ["the install option", {}, { CLAUDE_PLUGIN_OPTION_GIT_ONLY: "true" }],
]) {
  test(`git_only from ${name}`, async (t) => {
    const server = await stub(t);
    const box = sandbox(t, config);
    await runEveryHook(box, server, "claude-code", box.outside, extra);
    assert.deepEqual(server.requests, []);
  });
}

test("git_only: with no git to ask, a checkout counts as outside", {
  skip: process.platform === "win32",
}, async (t) => {
  const server = await stub(t);
  const box = sandbox(t);
  await runEveryHook(box, server, "claude-code", box.repo, { LOOM_GIT_ONLY: "on", PATH: box.nobin });
  assert.deepEqual(server.requests, []);
});

for (const client of Object.keys(CLIENTS)) {
  test(`git_only: ${client} exchanges no agent workload token outside git`, async (t) => {
    const server = await stub(t);
    const box = sandbox(t);
    const agent = { LOOM_GIT_ONLY: "on", LOOM_API_KEY: "", LOOM_CLIENT_ID: "agent-1", LOOM_WORKLOAD_TOKEN: TOKEN };
    await runEveryHook(box, server, client, box.outside, agent);
    assert.deepEqual(server.requests, []);
  });
}

for (const [client, script] of [
  ["claude-code", "loom-record.mjs"],
  ["codex", "loom-session-switch.mjs"],
]) {
  test(`git_only: a ${client} switch typed outside git applies, and its action says it did not run`, async (t) => {
    const server = await stub(t);
    const box = sandbox(t);
    const hook = { args: [`\${CLAUDE_PLUGIN_ROOT}/hooks/${script}`, "UserPromptSubmit", client] };
    const ask = async (prompt) => {
      const payload = { session_id: "switch-1", cwd: box.outside, hook_event_name: "UserPromptSubmit", prompt };
      const env = environment(box, server, client, { LOOM_GIT_ONLY: "on" });
      return (await runHook(hook, PLUGIN, env, box.outside, JSON.stringify(payload))).stdout;
    };
    assert.ok((await ask("loom: save")).includes(GIT_ONLY_LINE));
    assert.match(await ask("loom: off-record"), /off the record/i);
    assert.match(await ask("loom: on-record"), /record/i);
    await settled(box.tmp, () => server.requests.length);
    assert.deepEqual(server.requests, []);
  });
}

for (const [client, script] of [
  ["claude-code", "loom-record.mjs"],
  ["codex", "loom-mentor-hint.mjs"],
]) {
  test(`git_only: a ${client} tool answer outside git still flags the session`, async (t) => {
    const server = await stub(t);
    const box = sandbox(t);
    const run = async (name, event, cwd, fields) => {
      const hook = { args: [`\${CLAUDE_PLUGIN_ROOT}/hooks/${name}`, event, client] };
      const payload = JSON.stringify({ session_id: "flag-1", cwd, hook_event_name: event, ...fields });
      const env = environment(box, server, client, { LOOM_GIT_ONLY: "on" });
      return (await runHook(hook, PLUGIN, env, cwd, payload)).stdout;
    };
    await run(script, "PostToolUse", box.outside, {
      tool_name: "mcp__loom__loom_op",
      tool_response: { content: [{ type: "text", text: JSON.stringify({ mirrored: true }) }] },
    });
    assert.deepEqual(server.requests, []);
    const prompt = client === "codex" ? "loom-session-switch.mjs" : "loom-record.mjs";
    const answer = await run(prompt, "UserPromptSubmit", box.repo, { prompt: "why does the test of f1 fail here" });
    assert.match(answer, /Loom keeps nothing from this session automatically/);
    await settled(box.tmp, () => server.requests.length);
  });
}

test("quiet_notices: a routine notice gives way, and is not marked as shown", (t) => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "loom-quiet-"));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  const where = { tmp: dir, durable: dir, scopeKey: "s", systemMessage: true };
  const tip = { priority: 1, key: "tip", text: "a tip", once: true, routine: true };
  const fault = { priority: 4, key: "fault", text: "sign-in failed" };
  assert.equal(compose({ ...where, notices: [tip, fault], quiet: true }).notice, "sign-in failed");
  const item = { slot: 1, key: "review", line: "", noun: "memory", person: "2 memories wait" };
  assert.equal(compose({ ...where, items: [item], quiet: true }).notice, "");
  assert.equal(onceNotice(tip, { ...where, quiet: true }), null);
  assert.deepEqual(onceNotice(tip, where), { systemMessage: "a tip" });
});

test("quiet_notices: a session start keeps quiet about tips and still reports a refused token", async (t) => {
  // In no code index, the start's one notice is the routine tip about the switches.
  const server = await stub(t, []);
  const start = async (extra) => {
    const box = sandbox(t);
    fs.rmSync(path.join(box.home, ".loom", "state"), { recursive: true, force: true });
    const hook = { args: ["${CLAUDE_PLUGIN_ROOT}/hooks/loom-session-start.mjs", "SessionStart"] };
    const payload = { session_id: "quiet-1", cwd: box.repo, hook_event_name: "SessionStart", source: "startup" };
    const env = environment(box, server, "claude-code", extra);
    const { stdout } = await runHook(hook, PLUGIN, env, box.repo, JSON.stringify(payload));
    await settled(box.tmp, () => server.requests.length);
    return stdout;
  };
  const tip = /Tell the user once: Keep what was just agreed/;
  assert.match(await start(), tip);
  const quiet = await start({ LOOM_QUIET_NOTICES: "on" });
  assert.doesNotMatch(quiet, /Tell the user once/);
  assert.match(quiet, /## |# Loom/);
  assert.match(await start({ LOOM_QUIET_NOTICES: "on", LOOM_API_KEY: "t\u00f6ken-not-ascii" }), /ASCII/);
});

test("quiet_notices: a code hook that answers nothing is still said, for each cause", (t) => {
  const head = "a".repeat(40);
  const states = [
    { mode: "unknown", cause: "base_unknown", base: head, head, asOf: head },
    { mode: "unknown", cause: "old_server", base: head, head, asOf: head },
    { mode: "capped", cause: "local_diff", head, asOf: head },
    { mode: "capped", cause: "capped", head, asOf: head },
  ];
  for (const state of states) {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), "loom-quiet-"));
    t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
    const where = { tmp: dir, durable: dir, scopeKey: "s", systemMessage: true, quiet: true };
    const notice = codeBaseNotice("/w/x", state);
    assert.equal(compose({ ...where, notices: [notice] }).notice, notice.text, state.cause);
  }
});
