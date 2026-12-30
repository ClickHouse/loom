#!/usr/bin/env node
// One coding session of a plugin, played the way its host starts the hooks
// (the plugin's hooks/hooks.json: every hook an event takes, all at once, the
// same stdin to each), in a checkout whose origin is a GitHub remote, against
// a recorder that logs every request and forwards it to a real Loom server.
// tests/integration/test_plugin_run_ledger.py runs it and reads what the run
// recorded.
//
//   node run-ledger-session.mjs --plugin claude-code|codex --server <url>
//     --org <org> --namespace <ns> --scenario ledger|overlap-a|overlap-b|questions|labels|per-item
//     [--branch <name>] [--readns <ns> --readkey <key>] [--said <text>] [--end <reason>]
//     [--toolset <listing>] [--toolresult <file>] [--peritem <value>] [--prompt <text>]
//     [--lineage on] [--surfaces on] [--work <names>] [--pr <number>] [--flush on]
//     [--review on] [--origin <url>] [--root <dir>] --report <file>
//
// LOOM_API_KEY holds the token; the checkout is on `--branch` (default fix/f1),
// its origin is `--origin` (default ORIGIN), and Claude Code's MCP entry mounts
// `--toolset` (default coding). `--root` names an `integrations/` tree whose
// plugin the session runs, an earlier release's, in place of this one's; every
// request of such a session keeps its `answer`.
// Scenario `ledger`: a prompt, a permission
// prompt, a test run that fails after it, the same run failing again and then
// passing, a `git commit`, a `gh pr create` that prints a pull request of the
// checkout's origin, a reply that ends the turn, the session's end. After each
// step the session drains and the run is read with run.get (straight from the
// server, so the read is not one of the session's requests). The report is
// {session_id, run_id, nonce, requests: [{at_ms, path, body}], outputs:
// {<event>: stdout}, states: {<step>: run.get's state}, checks: {<step>:
// run.get's checks and check_runs}, codes: {<step>: run.get's code}, active:
// run.active's answer for the pull request after the end}, the steps being
// prompt, permission, tool, checks, commit, pr, stop and end; `nonce` is in
// the reply's first sentence.
//
// Scenario `overlap-a`: a prompt, an edit of src/billing.py and a reply, and
// no session end, so the run stays active. Scenario `overlap-b`: a prompt, an
// edit of src/billing.py, an edit of src/notes.py, a reply and the session's
// end. Their report also has `edits: {billing, notes}`, what the hooks
// printed before each edit (PreToolUse), and `marks: {billing, notes}`, the
// ms each edit's PreToolUse started and `<file>_after` its PostToolUse.
//
// Scenario `questions`: five session starts, whose outputs are the report's
// `starts`, then a prompt; under Claude Code the agent asks the person one
// question with AskUserQuestion, which the person answers, and the run's
// decisions are read after it (`decisions: {asked}`); then the session's end.
//
// Scenario `labels`: a session start; under Claude Code, the headers helper of
// the session's MCP connection (its headers, without the token, are the
// report's `helper`); a prompt; the memory `--readkey` of `--readns`, read as
// the agent reads it through its connection, under the run the helper names
// (`read`, memory.get's answer); a reply; a second prompt and a second reply
// that changes the working-memory note; with `--said`, a last prompt that is
// only `loom: save "<text>"`, a rule the person keeps as typed; with `--end`, the
// session's end for that reason. The report's `prompts` holds, for each prompt, what
// each of its hooks printed ([{script, stdout}]), and its `notes` each hook write
// (working_memory.set, memory.set) with the `status` and `answer` the server gave.
// Each request carries the `status` the server answered, and one it refused, or a
// hook write, its `answer`, in `requests`.
//
// Scenario `per-item`: the hooks run with LOOM_AUTOMATIC_PER_ITEM set to
// `--peritem`. A session start; a prompt; the agent's `loom_search`, whose
// MCP result (`--toolresult`, a JSON file the caller asked the server for) its
// PreToolUse and PostToolUse hooks read; a reply; a second prompt and reply.
// `--prompt` is the first prompt. The report's `read_at` is the index in
// `requests` of the first request made from that PostToolUse on, `prompt_at` that of
// the first made from the first prompt on, and `prompts` what each prompt's hooks
// printed. Every request carries its X-Loom-Read
// header as `read`, and each `context.pack`, `memory.get`, `session.brief_list`,
// `run.begin` and read of the hooks' other surfaces (`OTHER_READS`) its `answer`.
// With `--surfaces on`, the second reply is followed by those surfaces' steps:
// an edit of src/billing.py (Claude Code's Edit, Codex's apply_patch), a prompt
// that is only `loom: work <name>` for each name `--work` lists (comma
// separated), the person's capture review prompt and a `gh pr edit` of pull
// request `--pr` (default 7) of the checkout's origin, which a `gh` on the
// hooks' PATH answers as a PR of the checkout's branch; the checkout holds
// CLAUDE.md and AGENTS.md, the instruction files the session start's rule
// offer plans against. With `--flush on` (Claude Code only), a third turn
// runs `mypy src` and then `mypy --pretty src`, a command convention the
// session counts, and the session ends, so its flusher writes the
// repository's conventions row, the row a bug-report prompt reads.
// With `--review on`, the hooks run with LOOM_CAPTURE_REVIEW on, so in a
// namespace that is the token's own the session start counts what waits for
// the person's review with a count-only `memory.proposals`.
// With `--lineage on` (Claude Code only), the
// session's shell file is CLAUDE_ENV_FILE, and the sessions that descend from
// it follow, each played as Claude Code starts it: a subagent the agent starts
// for a task, the session resumed, a `claude -p` started from its shell (a
// session of its own whose hooks run with what the shell file exports) and a
// fork (a new id, started as a resume, whose transcript begins with the rows it
// copied), each but the subagent with a prompt and a reply. The report's
// `lineage` holds, for each of them, the indexes in `requests` of its first
// request (`from`) and of the first after it (`to`), and what its hooks printed
// (`printed`), and for the fork its own run (`run_id`); `run_id` is the
// session's run.
import { execFileSync } from "node:child_process";
import { randomUUID } from "node:crypto";
import fs from "node:fs";
import http from "node:http";
import os from "node:os";
import path from "node:path";
import { setTimeout as delay } from "node:timers/promises";
import { fileURLToPath } from "node:url";

import { hostEnv } from "../host-env.mjs";
import { codexManifest, runHook, wired } from "../mode-session.mjs";
import { PHRASE } from "../../lib/capture-review.mjs";
import { readRunState } from "../../lib/run-hook.mjs";

// This tree's `integrations/`, whose plugins a session runs unless `--root` names another.
const TREE = fileURLToPath(new URL("../../..", import.meta.url));
export const ORIGIN = "https://github.com/loom-e2e/app.git";
// A flusher job, or a payload handed to the recording launcher.
const JOB_RE = /^loom-(?:record-\w+|flush)-\d+-\d+\.json$/;
const SCENARIOS = ["ledger", "overlap-a", "overlap-b", "questions", "labels", "per-item"];
// The hook writes whose answers the `labels` report keeps.
const HOOK_WRITES = new Set(["/v1/working_memory.set", "/v1/memory.set"]);
// The reads of the hooks' other surfaces: the file hook's, the brief switch's, capture
// review's, the session start's correction offers and rule offer, and the PR offer's.
const OTHER_READS = [
  "/v1/memory.for_file",
  "/v1/session.brief_get",
  "/v1/memory.proposals",
  "/v1/memory.user_corrections.list",
  "/v1/memory.instructions_plan",
  "/v1/decision.pr_block",
];
// The requests whose answers the report keeps, whatever their status: the hook writes,
// the packs, repository rows, brief lists and other surfaces the hooks read, and the run's
// begin, which names the run it continues.
const ANSWERED = new Set([
  ...HOOK_WRITES,
  ...OTHER_READS,
  "/v1/context.pack",
  "/v1/memory.get",
  "/v1/session.brief_list",
  "/v1/run.begin",
]);
// What the `gh` on a `--surfaces` session's PATH answers of the pull request it edits and
// of its repository: a PR of the checkout's branch, pushed by the owner of the checkout's
// origin, that changes the file the session edits, on a private repository.
const ghScript = (branch, owner) => `#!/bin/sh
case "$1 $2" in
  "pr view") echo '{"files":[{"path":"src/billing.py"}],"changedFiles":1,"headRefName":"${branch}","headRepositoryOwner":{"login":"${owner}"}}' ;;
  "repo view") echo '{"visibility":"PRIVATE"}' ;;
  *) exit 1 ;;
esac
`;
const USAGE =
  "usage: run-ledger-session.mjs --plugin claude-code|codex --server <url> --org <org> --namespace <ns> " +
  "--scenario ledger|overlap-a|overlap-b|questions|labels|per-item [--branch <name>] " +
  "[--readns <ns> --readkey <key>] [--said <text>] [--end <reason>] [--toolset <listing>] " +
  "[--toolresult <file>] [--peritem <value>] [--prompt <text>] [--lineage on] [--surfaces on] " +
  "[--work <names>] [--pr <number>] [--flush on] [--review on] [--origin <url>] [--root <dir>] " +
  "--report <file>";
// The question of the `questions` scenario and the label the person picks.
const ASKED = {
  question: "Which retry policy should the export job use?",
  header: "Retries",
  options: [
    { label: "Exponential backoff", description: "spreads the load the upstream rate-limits" },
    { label: "Fixed 30 s", description: "simpler to reason about" },
  ],
  multiSelect: false,
};
const PICKED = "Exponential backoff";

function parseArgs(argv) {
  const out = {};
  for (let i = 0; i < argv.length; i += 2) {
    const key = /^--([a-z]+)$/.exec(argv[i])?.[1];
    if (!key || argv[i + 1] === undefined) throw new Error(`bad argument ${argv[i]}`);
    out[key] = argv[i + 1];
  }
  const known = ["claude-code", "codex"].includes(out.plugin) && SCENARIOS.includes(out.scenario);
  const perItem = out.scenario === "per-item";
  const read = !perItem || out.toolresult;
  // The optional steps of a `per-item` session: the descendants and the conventions row
  // of Claude Code's alone, and not both, since the row's session ends before any descends.
  const step = (value, allowed = true) => value === undefined || (value === "on" && perItem && allowed);
  const cc = out.plugin === "claude-code";
  const steps =
    step(out.lineage, cc && out.flush === undefined) &&
    step(out.flush, cc) &&
    step(out.surfaces) &&
    step(out.review) &&
    (out.work === undefined || out.surfaces === "on") &&
    (out.pr === undefined || (out.surfaces === "on" && /^[1-9]\d*$/.test(out.pr)));
  if (!known || !read || !steps || !out.server || !out.org || !out.namespace || !out.report) throw new Error(USAGE);
  return { branch: "fix/f1", toolset: "coding", origin: ORIGIN, work: "", pr: "7", ...out };
}

/** Logs each request as it arrives and forwards it to `target` with session protection
 *  declared; with `every`, each request keeps its answer. */
async function recorder(target, every = false) {
  const requests = [];
  let inFlight = 0;
  const server = http.createServer((req, res) => {
    inFlight += 1;
    const entry = { at_ms: Date.now(), path: req.url, body: "", read: req.headers["x-loom-read"] ?? "" };
    requests.push(entry);
    const chunks = [];
    req.on("data", (c) => chunks.push(c));
    req.on("end", async () => {
      const body = Buffer.concat(chunks);
      entry.body = body.toString("utf8");
      const headers = { ...req.headers };
      for (const h of ["host", "connection", "content-length", "transfer-encoding", "keep-alive"]) delete headers[h];
      // The hooks declare no session protection, and a server that holds a mirror takes
      // session content only from a client that does: the driver declares for them.
      headers["x-loom-session-protection"] = "v1";
      try {
        const r = await fetch(new URL(req.url, target), {
          method: req.method,
          headers,
          body: ["GET", "HEAD"].includes(req.method) ? undefined : body,
        });
        const answer = Buffer.from(await r.arrayBuffer());
        entry.status = r.status;
        if (every || r.status >= 400 || ANSWERED.has(new URL(req.url, target).pathname)) {
          entry.answer = answer.toString("utf8");
        }
        res.writeHead(r.status, { "content-type": r.headers.get("content-type") || "application/json" });
        res.end(answer);
      } catch {
        res.writeHead(502);
        res.end();
      } finally {
        inFlight -= 1;
      }
    });
  });
  await new Promise((r) => server.listen(0, "127.0.0.1", r));
  return {
    url: `http://127.0.0.1:${server.address().port}`,
    requests,
    busy: () => inFlight > 0,
    close: () => {
      server.closeAllConnections();
      server.close();
    },
  };
}

/** A home, a temp directory, a folder of programs the hooks find first on their
 *  PATH (`bin`) and a checkout on `branch`, its origin `origin` with a default
 *  branch, so the hooks find a repository, HEAD and merge base; with `surfaces`,
 *  its instruction files and the `gh` that reads its PR. */
function sandbox(branch, origin, surfaces) {
  const dir = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "loom-run-ledger-")));
  const box = {
    dir,
    home: path.join(dir, "home"),
    tmp: path.join(dir, "tmp"),
    bin: path.join(dir, "bin"),
    cwd: path.join(dir, "work"),
  };
  for (const d of [path.join(box.home, ".loom"), box.tmp, box.bin, path.join(box.cwd, "src")])
    fs.mkdirSync(d, { recursive: true });
  fs.writeFileSync(path.join(box.cwd, "src", "app.py"), "def f1():\n    return 1\n");
  fs.writeFileSync(path.join(box.cwd, "src", "billing.py"), "RATE = 1\n");
  fs.writeFileSync(path.join(box.cwd, "src", "notes.py"), "NOTE = 1\n");
  if (surfaces) {
    for (const name of ["CLAUDE.md", "AGENTS.md"]) fs.writeFileSync(path.join(box.cwd, name), "# Rules\n\nRun mypy.\n");
    const owner = new URL(origin).pathname.split("/")[1];
    fs.writeFileSync(path.join(box.bin, "gh"), ghScript(branch, owner), { mode: 0o755 });
  }
  const git = (...a) => execFileSync("git", a, { cwd: box.cwd, stdio: "ignore" });
  git("init", "-q", "-b", "main");
  // The checkout's own committer: the hooks report only the commits it made.
  git("config", "user.name", "e2e");
  git("config", "user.email", "e2e@example.com");
  git("remote", "add", "origin", origin);
  git("add", "-A");
  git("commit", "-q", "-m", "base");
  git("update-ref", "refs/remotes/origin/main", "HEAD");
  git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main");
  git("checkout", "-q", "-b", branch);
  git("commit", "-q", "--allow-empty", "-m", "work");
  return { ...box, git, transcript: path.join(dir, "session.jsonl") };
}

/** No job file in two looks a second apart and nothing in flight, then six seconds more. */
async function drained(box, rec, timeoutMs = 60000) {
  const deadline = Date.now() + timeoutMs;
  const idle = () => !rec.busy() && !fs.readdirSync(box.tmp).some((n) => JOB_RE.test(n));
  for (;;) {
    if (idle()) {
      await delay(1000);
      if (idle()) break;
    }
    if (Date.now() > deadline) throw new Error(`the session did not drain: ${fs.readdirSync(box.tmp)}`);
    await delay(200);
  }
  await delay(6000);
}

async function main() {
  const opts = parseArgs(process.argv.slice(2));
  const cx = opts.plugin === "codex";
  const plugin = path.join(opts.root ? path.resolve(opts.root) : TREE, cx ? "codex-plugin" : "claude-code-plugin");
  const read = JSON.parse(fs.readFileSync(path.join(plugin, "hooks", "hooks.json"), "utf8"));
  const manifest = cx ? codexManifest(read) : read;
  const token = process.env.LOOM_API_KEY || "";
  // An earlier release's hooks read what this tree's may not: each answer is kept.
  const rec = await recorder(opts.server, Boolean(opts.root));
  const box = sandbox(opts.branch, opts.origin, opts.surfaces);
  const sid = `${opts.scenario}-${opts.plugin}-${randomUUID()}`;
  const nonce = `loom-ledger-${randomUUID().replaceAll("-", "")}`;
  const env = hostEnv({
    PATH: [box.bin, process.env.PATH].filter(Boolean).join(path.delimiter),
    HOME: box.home,
    TMPDIR: box.tmp,
    LOOM_BASE_URL: rec.url,
    LOOM_API_KEY: token,
    LOOM_ORG: opts.org,
    LOOM_NAMESPACE: opts.namespace,
    LOOM_AUTO_SIGNUP: "off",
    LOOM_HOOK_TIMEOUT_MS: "5000",
    LOOM_CONV_SETTLE_MS: "0",
    ...(opts.peritem ? { LOOM_AUTOMATIC_PER_ITEM: opts.peritem } : {}),
    ...(opts.review ? { LOOM_CAPTURE_REVIEW: "on" } : {}),
    ...(opts.lineage ? { CLAUDE_ENV_FILE: path.join(box.dir, "session-env.sh") } : {}),
    ...(cx
      ? {}
      : {
          CLAUDE_PLUGIN_ROOT: plugin,
          CLAUDE_PLUGIN_OPTION_SERVER_URL: `${rec.url}/mcp?toolset=${encodeURIComponent(opts.toolset)}&schema_profile=plugin`,
        }),
  });
  const outputs = {};
  // What each hook of the last event printed, and of every event so far.
  let printed = [];
  const heard = [];
  // The session the hooks serve: its id, its transcript and its hooks' environment. A
  // session that descends from it is named the same way (`as`).
  const self = { session_id: sid, transcript_path: box.transcript, env };
  // Claude Code's transcript rows; Codex hands the hooks none, and they read the turn journal.
  const row = (type, message, as = self) => {
    const at = new Date().toISOString();
    fs.appendFileSync(
      as.transcript_path,
      `${JSON.stringify({ uuid: randomUUID(), timestamp: at, sessionId: as.session_id, type, message })}\n`,
    );
  };
  const fire = async (event, payload = {}, tool = "", as = self) => {
    const stdin = JSON.stringify({
      hook_event_name: event,
      session_id: as.session_id,
      transcript_path: cx ? null : as.transcript_path,
      cwd: box.cwd,
      ...payload,
    });
    const hooks = wired(manifest, event, event === "SessionStart" ? payload.source : tool, payload.tool_input);
    const done = await Promise.all(hooks.map((h) => runHook(h, plugin, as.env, box.cwd, stdin)));
    for (const d of done) {
      if (d.code !== 0 || d.stderr.trim()) throw new Error(`${d.script} ${event}: exit ${d.code} ${d.stderr}`);
    }
    printed = done.map((d) => ({ script: d.script, stdout: d.stdout }));
    heard.push(...printed.map((p) => ({ event, ...p })));
    const stdout = done.map((d) => d.stdout).join("");
    outputs[event] = (outputs[event] || "") + stdout;
    return stdout;
  };
  const states = {};
  const checks = {};
  const codes = {};
  const decisions = {};
  const starts = [];
  const prompts = [];
  let helper = null;
  let served = null;
  let active = null;
  let runId = "";
  let readAt = null;
  let promptAt = null;
  const lineage = {};
  // An op asked of the server straight, not through the session's recorder.
  const ask = async (op, body, headers = {}) => {
    const r = await fetch(new URL(`/v1/${op}`, opts.server), {
      method: "POST",
      headers: {
        "content-type": "application/json",
        authorization: `Bearer ${token}`,
        "x-loom-session-protection": "v1",
        ...headers,
      },
      body: JSON.stringify({ org: opts.org, namespace: opts.namespace, ...body }),
    });
    return r.ok ? await r.json() : {};
  };
  const snapshot = async (step) => {
    await drained(box, rec);
    runId ||= readRunState(sid, box.tmp).run_id || "";
    const got = await ask("run.get", { run_id: runId });
    states[step] = got.state ?? null;
    checks[step] = { checks: got.checks ?? [], check_runs: got.check_runs ?? [] };
    codes[step] = got.code ?? null;
    decisions[step] = got.decisions ?? [];
  };
  const shellOf = (command) =>
    cx
      ? { tool: "shell", input: { command: ["bash", "-lc", command] } }
      : { tool: "Bash", input: { command, description: "run the command" } };
  const tests = "python3 -m pytest -q";
  const shell = shellOf(tests);
  // One shell call: Claude Code runs PostToolUseFailure for a command that
  // failed, with its output in `error`; Codex runs PostToolUse with the output
  // text alone, whatever the status.
  let calls = 0;
  const shellRun = async (command, output, failed = false) => {
    const { tool, input } = shellOf(command);
    calls += 1;
    const call = { tool_name: tool, tool_input: input, tool_use_id: `${cx ? "call" : "toolu"}_e2e_${calls}` };
    const [event, result] = cx
      ? ["PostToolUse", { tool_response: output }]
      : failed
        ? ["PostToolUseFailure", { error: `Exit code 1\n${output}` }]
        : ["PostToolUse", { tool_response: { stdout: output, stderr: "", interrupted: false } }];
    await fire("PreToolUse", call, tool);
    await fire(event, { ...call, ...result }, tool);
  };
  const testRun = (output, failed) => shellRun(tests, output, failed);
  const failing = "..F\n==== 1 failed, 2 passed in 0.03s ====\n";
  const reply = `Fixed f1 for ${nonce}. The tests pass.`;
  const edits = {};
  const marks = {};
  // One edit of src/<name>.py, made in the checkout between its PreToolUse and
  // its PostToolUse: Claude Code's Edit, Codex's apply_patch.
  const edit = async (name, before, after) => {
    const rel = `src/${name}.py`;
    const { tool, input, response } = cx
      ? {
          tool: "apply_patch",
          input: { input: `*** Begin Patch\n*** Update File: ${rel}\n@@\n-${before}\n+${after}\n*** End Patch\n` },
          response: `Success. Updated the following files:\nM ${rel}\n`,
        }
      : {
          tool: "Edit",
          input: { file_path: path.join(box.cwd, rel), old_string: before, new_string: after },
          response: { filePath: path.join(box.cwd, rel), success: true },
        };
    calls += 1;
    const call = { tool_name: tool, tool_input: input, tool_use_id: `${cx ? "call" : "toolu"}_e2e_${calls}` };
    marks[name] = Date.now();
    edits[name] = await fire("PreToolUse", call, tool);
    fs.writeFileSync(path.join(box.cwd, rel), `${after}\n`);
    marks[`${name}_after`] = Date.now();
    await fire("PostToolUse", { ...call, tool_response: response }, tool);
  };
  const prompted = async (prompt) => {
    await fire("SessionStart", { source: "startup" });
    await fire("UserPromptSubmit", { prompt });
    if (!cx) row("user", { role: "user", content: prompt });
    await snapshot("prompt");
  };
  const replied = async (text) => {
    if (!cx) {
      const usage = { input_tokens: 10, output_tokens: 5 };
      row("assistant", {
        id: "msg_1",
        model: "claude-e2e",
        role: "assistant",
        content: [{ type: "text", text }],
        usage,
      });
    }
    await fire("Stop", { stop_hook_active: false, last_assistant_message: text });
    await snapshot("stop");
  };

  try {
    if (opts.scenario === "per-item") {
      const turn = async (prompt, text, agent = async () => {}) => {
        await fire("UserPromptSubmit", { prompt });
        prompts.push(printed);
        if (!cx) row("user", { role: "user", content: prompt });
        await drained(box, rec);
        await agent();
        if (!cx)
          row("assistant", {
            id: randomUUID(),
            model: "claude-e2e",
            role: "assistant",
            content: [{ type: "text", text }],
          });
        await fire("Stop", { stop_hook_active: false, last_assistant_message: text });
        await drained(box, rec);
      };
      // The Loom tool's name as each host gives it to the hooks.
      const tool = cx ? "mcp__loom__loom_search" : "mcp__plugin_clickhouse-loom_loom__loom_search";
      const id = `${cx ? "call" : "toolu"}_e2e_search`;
      const call = { tool_name: tool, tool_input: { query: "archive note" }, tool_use_id: id };
      const response = JSON.parse(fs.readFileSync(opts.toolresult, "utf8"));
      await fire("SessionStart", { source: "startup" });
      await drained(box, rec);
      promptAt = rec.requests.length;
      await turn(opts.prompt ?? "summarise the archive note", "The archive note is summarised.", async () => {
        await fire("PreToolUse", call, tool);
        await drained(box, rec);
        readAt = rec.requests.length;
        await fire("PostToolUse", { ...call, tool_response: response }, tool);
        await drained(box, rec);
      });
      await turn("and what comes next", "Next comes the review.");
      if (opts.surfaces) {
        await turn("raise the billing rate", "Raised the billing rate.", () => edit("billing", "RATE = 1", "RATE = 2"));
        // A prompt that is only the switch: the hook answers it.
        for (const name of opts.work.split(",").filter(Boolean)) {
          await fire("UserPromptSubmit", { prompt: `loom: work ${name}` });
          prompts.push(printed);
          await drained(box, rec);
        }
        await turn(PHRASE.review, "No memories wait for your review.");
        const pr = `${opts.origin.replace(/\.git$/, "")}/pull/${opts.pr}\n`;
        await turn("note the rate change on the pull request", "The pull request notes it.", () =>
          shellRun(`gh pr edit ${opts.pr} --add-label billing`, pr),
        );
      }
      if (opts.flush) {
        await turn("type-check the billing module", "The billing module type-checks.", async () => {
          await shellRun("mypy src", "src/billing.py:1: note: checked\n");
          await shellRun("mypy --pretty src", "Success: no issues found in 3 source files\n");
        });
        await fire("SessionEnd", { reason: "exit" });
        await drained(box, rec);
      }
      if (opts.lineage) await descend(self, box, rec, { fire, row, heard, lineage });
      runId = readRunState(sid, box.tmp).run_id || "";
      return;
    }
    if (opts.scenario === "labels") {
      await fire("SessionStart", { source: "startup" });
      if (!cx) {
        // Claude Code opens the session's MCP connection with the headers its helper prints.
        const helperScript = path.join(plugin, "bin", "loom-mcp-headers.mjs");
        const { Authorization: _token, ...headers } = JSON.parse(
          execFileSync(process.execPath, [helperScript], { env, cwd: box.cwd, encoding: "utf8" }),
        );
        helper = headers;
      }
      const turn = async (prompt) => {
        await fire("UserPromptSubmit", { prompt });
        prompts.push(printed);
        if (!cx) row("user", { role: "user", content: prompt });
        await drained(box, rec);
      };
      const reply = async (text) => {
        if (!cx)
          row("assistant", {
            id: randomUUID(),
            model: "claude-e2e",
            role: "assistant",
            content: [{ type: "text", text }],
          });
        await fire("Stop", { stop_hook_active: false, last_assistant_message: text });
        await drained(box, rec);
      };
      await turn("write up the release plan");
      // The agent reads the restricted memory through its connection, under the connection's run.
      const run = helper?.["X-Loom-Run-Id"] ? { "x-loom-run-id": helper["X-Loom-Run-Id"] } : {};
      served = await ask("memory.get", { namespace: opts.readns, agent: "seed", memory_key: opts.readkey }, run);
      await reply("The release plan follows the train in the notes.");
      await turn("and the rollback steps");
      await reply("Rollback reverts the last train.");
      if (opts.said) {
        // A prompt that is only the switch: the hook answers it, and the model never sees it.
        await fire("UserPromptSubmit", { prompt: `loom: save "${opts.said}"` });
        prompts.push(printed);
        await drained(box, rec);
      }
      if (opts.end) {
        await fire("SessionEnd", { reason: opts.end });
        await drained(box, rec);
      }
      return;
    }
    if (opts.scenario === "questions") {
      // One notice for the person a start: those due before the questions' go first.
      for (let i = 0; i < 5; i++) starts.push(await fire("SessionStart", { source: "startup" }));
      await fire("UserPromptSubmit", { prompt: "add retries to the export job" });
      if (!cx) {
        row("user", { role: "user", content: "add retries to the export job" });
        await snapshot("prompt");
        const call = { tool_name: "AskUserQuestion", tool_input: { questions: [ASKED] }, tool_use_id: "toolu_e2e_ask" };
        await fire("PreToolUse", call, "AskUserQuestion");
        const response = { questions: [ASKED], answers: { [ASKED.question]: PICKED } };
        await fire("PostToolUse", { ...call, tool_response: response }, "AskUserQuestion");
        await snapshot("asked");
      }
      await fire("SessionEnd", { reason: "exit" });
      await snapshot("end");
      return;
    }
    if (opts.scenario === "overlap-a") {
      await prompted("raise the billing rate");
      await edit("billing", "RATE = 1", "RATE = 2");
      await snapshot("billing");
      await replied("Raised the billing rate.");
      return;
    }
    if (opts.scenario === "overlap-b") {
      await prompted("raise the billing rate and add a note");
      await edit("billing", "RATE = 1", "RATE = 3");
      await snapshot("billing");
      await edit("notes", "NOTE = 1", "NOTE = 2");
      await snapshot("notes");
      await replied("Raised the billing rate and added a note.");
      await fire("SessionEnd", { reason: "exit" });
      await snapshot("end");
      return;
    }
    await fire("SessionStart", { source: "startup" });
    const prompt = "fix f1 so it returns two";
    await fire("UserPromptSubmit", { prompt });
    if (!cx) row("user", { role: "user", content: prompt });
    await snapshot("prompt");
    await fire("PermissionRequest", { tool_name: shell.tool, tool_input: shell.input }, shell.tool);
    await snapshot("permission");
    await testRun(failing, true);
    await snapshot("tool");
    await testRun(failing, true);
    await testRun("...\n==== 3 passed in 0.02s ====\n", false);
    await snapshot("checks");
    // The commit is made in the checkout before its PostToolUse, as the
    // shell call made it: the hooks only watch the call.
    fs.writeFileSync(path.join(box.cwd, "src", "app.py"), "def f1():\n    return 2\n");
    box.git("commit", "-q", "-am", "Return two from f1");
    await shellRun('git commit -am "Return two from f1"', "[fix/f1 5d1e2f3] Return two from f1\n 1 file changed\n");
    await snapshot("commit");
    await shellRun("gh pr create --fill", "Creating pull request for fix/f1\nhttps://github.com/loom-e2e/app/pull/7\n");
    await snapshot("pr");
    if (!cx) {
      const usage = { input_tokens: 10, output_tokens: 5 };
      row("assistant", {
        id: "msg_1",
        model: "claude-e2e",
        role: "assistant",
        content: [{ type: "text", text: reply }],
        usage,
      });
    }
    await fire("Stop", { stop_hook_active: false, last_assistant_message: reply });
    await snapshot("stop");
    await fire("SessionEnd", { reason: "exit" });
    await snapshot("end");
    active = await ask("run.active", {
      repos: ["github.com/loom-e2e/app"],
      pr_number: 7,
      closed_within_seconds: 86400,
    });
  } finally {
    rec.close();
    fs.writeFileSync(
      opts.report,
      JSON.stringify({
        session_id: sid,
        run_id: runId,
        nonce,
        requests: rec.requests,
        outputs,
        states,
        checks,
        codes,
        active,
        edits,
        marks,
        decisions,
        starts,
        prompts,
        helper,
        read: served,
        notes: rec.requests
          .filter((r) => HOOK_WRITES.has(new URL(r.path, rec.url).pathname))
          .map(({ path: at, status, answer }) => ({ path: at, status, answer })),
        read_at: readAt,
        prompt_at: promptAt,
        lineage,
      }),
    );
    fs.rmSync(box.dir, { recursive: true, force: true, maxRetries: 5, retryDelay: 200 });
  }
}

/** The sessions that descend from the session `self` names, played after it as Claude
 *  Code starts each, into `lineage` ({<name>: {from, to, printed}}, the fork's with its
 *  `run_id`): a subagent, the session resumed, a `claude -p` started from its shell and
 *  a fork. */
async function descend(self, box, rec, { fire, row, heard, lineage }) {
  const { session_id: sid, env } = self;
  // One prompt and its reply in the session `as` names.
  const exchange = async (as, prompt, text) => {
    await fire("UserPromptSubmit", { prompt }, "", as);
    row("user", { role: "user", content: prompt }, as);
    await drained(box, rec);
    row(
      "assistant",
      { id: randomUUID(), model: "claude-e2e", role: "assistant", content: [{ type: "text", text }] },
      as,
    );
    await fire("Stop", { stop_hook_active: false, last_assistant_message: text }, "", as);
  };
  const step = async (name, play) => {
    const from = rec.requests.length;
    const said = heard.length;
    await play();
    await drained(box, rec);
    lineage[name] = { from, to: rec.requests.length, printed: heard.slice(said) };
  };
  // The agent's task for a subagent, then the subagent's start, whose hooks name the session.
  await step("subagent", async () => {
    const task = { subagent_type: "general-purpose", prompt: "Find the archive note again and summarise it." };
    const call = { type: "tool_use", id: "toolu_e2e_agent", name: "Agent", input: task };
    row("assistant", { id: randomUUID(), model: "claude-e2e", role: "assistant", content: [call] });
    await fire("SubagentStart", { agent_id: "agent-e2e", agent_type: task.subagent_type });
  });
  await step("resume", async () => {
    await fire("SessionStart", { source: "resume" });
    await exchange(self, "pick up where we left off", "Picked up where we left off.");
  });
  // What the session's shell file exports, which a `claude -p` started there inherits.
  const exported = fs.readFileSync(env.CLAUDE_ENV_FILE, "utf8").matchAll(/^export (\w+)='([^']*)'/gm);
  const shell = Object.fromEntries([...exported].map(([, name, value]) => [name, value]));
  const child = {
    session_id: `${sid}-child`,
    transcript_path: path.join(box.dir, "child.jsonl"),
    env: { ...env, ...shell, CLAUDE_ENV_FILE: path.join(box.dir, "child-env.sh") },
  };
  await step("child", async () => {
    await fire("SessionStart", { source: "startup" }, "", child);
    await exchange(child, "summarise the notes", "The notes are summarised.");
  });
  // Claude Code starts a fork as a resume, with a shell file of its own, and its transcript
  // names the session it copied.
  const fork = {
    session_id: `${sid}-fork`,
    transcript_path: path.join(box.dir, "fork.jsonl"),
    env: { ...env, CLAUDE_ENV_FILE: path.join(box.dir, "fork-env.sh") },
  };
  fs.copyFileSync(box.transcript, fork.transcript_path);
  await step("fork", async () => {
    await fire("SessionStart", { source: "resume" }, "", fork);
    await exchange(fork, "carry on from here", "Carried on from here.");
  });
  lineage.fork.run_id = readRunState(fork.session_id, box.tmp).run_id || "";
}

main().catch((e) => {
  console.error(e);
  process.exitCode = 1;
});
