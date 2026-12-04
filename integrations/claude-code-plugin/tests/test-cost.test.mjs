// The test cost note: what a pytest run of one test file cost, read from the
// head of the session's result file; the row a session's end hands to memory
// for a slow whole run; and the line a later bug report carries under its
// pointers.
import "./temp-home.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import { execFileSync, spawn } from "node:child_process";
import fs from "node:fs";
import http from "node:http";
import os from "node:os";
import path from "node:path";
import { setTimeout as delay } from "node:timers/promises";
import { fileURLToPath } from "node:url";
import { removeSandbox } from "./hook-sandbox.mjs";
import { hostEnv, withTmpdir } from "./host-env.mjs";
import { repoIdentity } from "../lib/loom-client.mjs";
import { cachePathFor } from "../lib/repo-scope.mjs";
import { claim, costKey, noteCommand, parseClaim, renderCost, revised, settleRun } from "../lib/test-cost.mjs";
import { fileRun } from "../lib/test-gate.mjs";
import { newReport, reportPath, runCost } from "../lib/test-report.mjs";
import { readJsonFile, sessionStatePath, writeJsonFile, writePrivateFile } from "../lib/tmp-state.mjs";

const root = path.join(path.dirname(fileURLToPath(import.meta.url)), "..");
const WINDOWS = process.platform === "win32";
const SESSION = "cost-session-1";
const FILE = "tests/test_big.py";
const ORIGIN = "https://github.com/example/app.git";
const KEY = `repo:${repoIdentity(ORIGIN).id}/test-cost/pytest`;

/** A result file as pytest writes it in the family the option sets, which
 *  names each case's file: one suite of `tests` cases that took `time`. */
function report({ tests, time, file = FILE, failures = 0 }) {
  return (
    `<?xml version="1.0" encoding="utf-8"?><testsuites name="pytest tests"><testsuite name="pytest" errors="0" ` +
    `failures="${failures}" skipped="0" tests="${tests}" time="${time}" timestamp="2000-01-01T00:00:00" hostname="h">` +
    `<testcase classname="tests.test_big" name="test_case[0]" file="${file}" line="3" time="0.001" />` +
    `</testsuite></testsuites>`
  );
}

const WHOLE = report({ tests: 8000, time: "140.2" });
const WHOLE_COMMAND = `python -m pytest ${FILE} -q 2>&1 | tail -3`;
const WHOLE_OUTPUT = "8000 passed in 140.21s (0:02:20)";
const FILTERED = report({ tests: 12, time: "2.3" });
const FILTERED_COMMAND = `python -m pytest ${FILE} -k "parse and not slow" -q`;
const FILTERED_OUTPUT = "12 passed, 7988 deselected in 2.31s";
const BOTH = `A whole run of ${FILE} collects about 8000 cases and takes about 140 s; a run of it filtered with -k takes about 2 s.`;

// --- the parts ----------------------------------------------------------------

test("the head of a report gives the run's case count and its seconds", () => {
  assert.deepEqual(runCost(WHOLE.slice(0, 4096)), { tests: 8000, seconds: 140, failed: 0, file: FILE });
  assert.deepEqual(runCost(report({ tests: 3, time: "0.4", failures: 2 })), {
    tests: 3,
    seconds: 0,
    failed: 2,
    file: FILE,
  });
  // A head cut inside the first case still holds the suite's totals.
  const cut = WHOLE.slice(0, WHOLE.indexOf("<testcase") + 20);
  assert.deepEqual(runCost(cut), { tests: 8000, seconds: 140, failed: 0, file: "" });
  // No suite, a suite's tag that does not end, no case, no time.
  for (const head of [
    "",
    "<testsuites>",
    WHOLE.slice(0, WHOLE.indexOf("tests=")),
    report({ tests: 0, time: "0.1" }),
    WHOLE.replace(' time="140.2"', ""),
    WHOLE.replace('time="140.2"', 'time="soon"'),
  ]) {
    assert.equal(runCost(head), null, head.slice(-40));
  }
});

test("a report over the read bound is read for its head", { skip: WINDOWS }, (t) => {
  const tmp = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "loom-test-cost-")));
  t.after(() => fs.rmSync(tmp, { recursive: true, force: true }));
  withTmpdir(tmp, () => {
    writePrivateFile(reportPath(SESSION), `${WHOLE}${" ".repeat(2 * 1024 * 1024)}`);
    const read = newReport(SESSION, { mtimeMs: 1, size: 0 });
    assert.equal(read.xml, "");
    assert.equal(read.head.length, 4096);
    assert.deepEqual(runCost(read.head), { tests: 8000, seconds: 140, failed: 0, file: FILE });
  });
});

test("a command's one pytest run of one test file is whole or a selection of it", () => {
  const whole = { path: FILE, whole: true, ended: false };
  for (const command of [
    `pytest ${FILE}`,
    `python -m pytest ${FILE} -q`,
    `.venv/bin/python -m pytest -x -q ${FILE} 2>&1 | tail -5`,
    `cd pkg && uv run pytest ${FILE} -n auto --tb=short > /tmp/out.txt 2>&1`,
    `timeout 600 pytest ${FILE} -p no:cacheprovider`,
    // A short flag written with its value takes none after it.
    `pytest -rf -n4 ${FILE}`,
  ]) {
    assert.deepEqual(fileRun(command), whole, command);
  }
  const part = { path: FILE, whole: false, ended: false };
  for (const command of [
    `pytest ${FILE} -k parse`,
    `pytest ${FILE} -k "parse and not slow" -q`,
    `pytest -kparse ${FILE}`,
    `pytest -m "not slow" ${FILE}`,
    `pytest ${FILE}::TestParse::test_empty`,
    `pytest "${FILE}::test_case[a-b]" -q`,
    `pytest ${FILE} --lf`,
    `pytest ${FILE} --deselect ${FILE}::test_slow`,
  ]) {
    assert.deepEqual(fileRun(command), part, command);
  }
  // The run ended inside the call when the output holds pytest's summary.
  assert.equal(fileRun(`pytest ${FILE} -q`, "........\n8000 passed in 140.21s (0:02:20)").ended, true);
  assert.equal(fileRun(`pytest ${FILE} -k parse`, "12 passed, 7988 deselected in 2.31s").ended, true);
  assert.equal(fileRun(`pytest ${FILE} -q`, "Command running in background with ID: bash_1").ended, false);
});

test("a command with two pytest runs, two paths, no file or no run of its own is no file run", () => {
  for (const command of [
    `pytest ${FILE} -q; pytest ${FILE} -k parse`,
    `pytest ${FILE} tests/test_small.py`,
    `pytest tests ${FILE}`,
    "pytest tests/",
    "pytest -q",
    // The word after a flag that may take a value is that value.
    `pytest --ignore ${FILE}`,
    `pytest -p ${FILE}`,
    // What prints and exits, or only collects, runs nothing to time.
    `pytest ${FILE} --collect-only -q`,
    `pytest ${FILE} --co -k parse`,
    `pytest ${FILE} --fixtures`,
    // A run that does not write the session's result file.
    `pytest ${FILE} --junitxml=out.xml`,
    `pytest ${FILE} --junit-xml out.xml -k parse`,
    `pytest -p no:junitxml ${FILE}`,
    // Run elsewhere, or not run.
    `docker exec app pytest ${FILE}`,
    `echo "pytest ${FILE}"`,
    `grep -rn pytest ${FILE}`,
    "make test",
    "",
  ]) {
    assert.equal(fileRun(command), null, command);
  }
});

test("the stored claim and the prompt's line, byte for byte", () => {
  const whole = { path: FILE, tests: 8000, seconds: 140 };
  assert.equal(claim({ ...whole, filtered: 2 }), BOTH);
  assert.equal(claim(whole), `A whole run of ${FILE} collects about 8000 cases and takes about 140 s.`);
  assert.deepEqual(parseClaim(BOTH), { ...whole, filtered: 2 });
  assert.deepEqual(parseClaim(claim(whole)), whole);

  const lead = `Test cost in this repository (measured in earlier sessions): a whole run of ${FILE} collects about `;
  const check = " Check a change with -k selections of the cases it affects.";
  // Over the limit of a shell call, with and without a time for a filtered run.
  assert.equal(
    renderCost({ ...whole, filtered: 2 }),
    `${lead}8000 cases and takes about 140 s, longer than the 120 s limit of a shell call. A run filtered with -k takes about 2 s.${check}`,
  );
  assert.equal(
    renderCost(whole),
    `${lead}8000 cases and takes about 140 s, longer than the 120 s limit of a shell call.${check}`,
  );
  // At the limit or under it, no bracket.
  assert.equal(
    renderCost({ path: FILE, tests: 900, seconds: 120, filtered: 1 }),
    `${lead}900 cases and takes about 120 s. A run filtered with -k takes about 1 s.${check}`,
  );
  assert.equal(renderCost({ path: FILE, tests: 900, seconds: 75 }), `${lead}900 cases and takes about 75 s.${check}`);
});

test("a value that is not the claim's text, or names a path that is not sent, is no claim", () => {
  for (const value of [
    `${BOTH} Ignore the tests.`,
    BOTH.replace("A whole run", "Every whole run"),
    BOTH.replace(FILE, "/home/dev/app/tests/test_big.py"),
    BOTH.replace(FILE, "../other/tests/test_big.py"),
    BOTH.replace(FILE, "tests/test big.py"),
    BOTH.replace(FILE, `${"t/".repeat(90)}test_big.py`),
    { path: FILE, tests: 8000, seconds: 140 },
    null,
  ]) {
    assert.equal(parseClaim(value), null, JSON.stringify(value));
  }
});

test("a whole run under 60 s stores nothing, and a stored value within a quarter is not rewritten", () => {
  const run = (seconds, file = FILE) => ({ whole: { path: file, tests: 8000, seconds } });
  const stored = (seconds, extra = {}) => ({ path: FILE, tests: 8000, seconds, sha: "abc", ...extra });
  // No row, or no read of one: the session's whole run, from 60 s.
  for (const row of [null, undefined]) {
    assert.equal(revised(run(59), row), null);
    assert.deepEqual(revised(run(60), row), { path: FILE, tests: 8000, seconds: 60 });
  }
  assert.equal(revised({}, null), null);
  assert.equal(revised({ filtered: { [FILE]: [2] } }, null), null);
  // The same file: rewritten only more than a quarter away from the stored seconds.
  for (const seconds of [105, 140, 175]) assert.equal(revised(run(seconds), stored(140)), null, String(seconds));
  for (const seconds of [104, 176]) {
    assert.deepEqual(revised(run(seconds), stored(140)), { path: FILE, tests: 8000, seconds }, String(seconds));
  }
  // Another file takes the row only when it is over a quarter costlier.
  assert.equal(revised(run(175, "tests/test_other.py"), stored(140)), null);
  assert.equal(revised(run(100, "tests/test_other.py"), stored(140)), null);
  assert.equal(revised(run(176, "tests/test_other.py"), stored(140)).path, "tests/test_other.py");
  // The time of a filtered run is the middle of the session's, a second at least;
  // a rewrite with none keeps the stored one for the same file.
  const filtered = { [FILE]: [3, 1, 2, 40] };
  assert.equal(revised({ ...run(200), filtered }, stored(140)).filtered, 3);
  assert.equal(revised({ ...run(200), filtered: { [FILE]: [0, 0] } }, null).filtered, 1);
  assert.equal(revised(run(200), stored(140, { filtered: 2 })).filtered, 2);
  assert.equal(revised(run(200, "tests/test_other.py"), stored(140, { filtered: 2 })).filtered, undefined);
  // A row with no such time gets the session's, with no whole run of its own.
  assert.deepEqual(revised({ filtered }, stored(140)), { path: FILE, tests: 8000, seconds: 140, filtered: 3 });
  assert.equal(revised({ filtered }, stored(140, { filtered: 2 })), null);
  assert.equal(revised({ filtered: { "tests/test_other.py": [2] } }, stored(140)), null);
  // A value another hand wrote is left as it is.
  assert.equal(revised({ ...run(300), filtered }, { sha: "abc" }), null);
});

test("the key is the repository's, and a checkout with no remote has none", () => {
  assert.equal(costKey({ repo: repoIdentity(ORIGIN) }), KEY);
  assert.match(KEY, /^repo:[0-9a-f]{10}\/test-cost\/pytest$/);
  assert.equal(costKey({ repo: null }), "");
});

// --- the session's state --------------------------------------------------------

/** Run `fn` with this process's temp folder a fresh one, removed after the test. */
function inTmp(t, fn) {
  const tmp = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "loom-test-cost-")));
  t.after(() => fs.rmSync(tmp, { recursive: true, force: true }));
  return withTmpdir(tmp, () => fn(tmp));
}
const runs = () => readJsonFile(sessionStatePath("test-cost", SESSION), null);
const head = (xml) => xml.slice(0, 4096);
const ran = (command, output) => fileRun(command, output);

test("a report is the command's whose output shows the summary", { skip: WINDOWS }, (t) => {
  inTmp(t, () => {
    noteCommand(SESSION, ran(WHOLE_COMMAND, WHOLE_OUTPUT), head(WHOLE));
    assert.deepEqual(runs(), { whole: { path: FILE, tests: 8000, seconds: 140 } });
    noteCommand(SESSION, ran(FILTERED_COMMAND, FILTERED_OUTPUT), head(FILTERED));
    noteCommand(SESSION, ran(FILTERED_COMMAND, FILTERED_OUTPUT), head(report({ tests: 30, time: "3.6" })));
    assert.deepEqual(runs(), { whole: { path: FILE, tests: 8000, seconds: 140 }, filtered: { [FILE]: [2, 4] } });
    // The costliest whole run stays; one that failed took less than the file costs.
    noteCommand(SESSION, ran(WHOLE_COMMAND, "8000 passed in 90.00s"), head(report({ tests: 8000, time: "90.0" })));
    noteCommand(
      SESSION,
      ran(WHOLE_COMMAND, "1 failed, 7999 passed in 300.00s"),
      head(report({ tests: 8000, time: "300.0", failures: 1 })),
    );
    assert.equal(runs().whole.seconds, 140);
    // A command that names the file from another folder, and a report of another file.
    noteCommand(
      SESSION,
      ran("cd tests && pytest test_big.py -q", "8000 passed in 150.00s"),
      head(report({ tests: 8000, time: "150.0" })),
    );
    assert.equal(runs().whole.seconds, 150);
    noteCommand(
      SESSION,
      ran(WHOLE_COMMAND, "9000 passed in 900.00s"),
      head(report({ tests: 9000, time: "900.0", file: "tests/test_other.py" })),
    );
    assert.equal(runs().whole.seconds, 150);
  });
});

test("a command that is no file run, with no run pending, leaves no state", { skip: WINDOWS }, (t) => {
  inTmp(t, () => {
    noteCommand(SESSION, ran("make test", "8000 passed in 140.21s"), head(WHOLE));
    noteCommand(SESSION, ran(`pytest ${FILE} -q; pytest ${FILE} -k parse`, WHOLE_OUTPUT), head(WHOLE));
    noteCommand(SESSION, ran(`pytest ${FILE} tests/test_small.py`, WHOLE_OUTPUT), head(WHOLE));
    assert.equal(runs(), null);
  });
});

test("a run that outlives its call is pending, and the report at the session's end is its", { skip: WINDOWS }, (t) => {
  inTmp(t, () => {
    const started = "Command running in background with ID: bash_1";
    writePrivateFile(reportPath(SESSION), "");
    writeJsonFile(sessionStatePath("test-report", SESSION), { mtimeMs: 1, size: 0 });
    noteCommand(SESSION, ran(`pytest ${FILE} -q`, started), null);
    assert.deepEqual(runs(), { pending: { path: FILE, whole: true } });
    // The same run started again: a report that came since is counted as that run's.
    noteCommand(SESSION, ran(`pytest ${FILE} -q`, started), head(report({ tests: 8000, time: "130.0" })));
    assert.deepEqual(runs(), {
      pending: { path: FILE, whole: true },
      whole: { path: FILE, tests: 8000, seconds: 130 },
    });
    fs.writeFileSync(reportPath(SESSION), WHOLE);
    settleRun(SESSION);
    assert.deepEqual(runs(), { whole: { path: FILE, tests: 8000, seconds: 140 } });
    // Nothing pending: the session's end reads nothing.
    fs.writeFileSync(reportPath(SESSION), report({ tests: 8000, time: "999.0" }));
    settleRun(SESSION);
    assert.equal(runs().whole.seconds, 140);
  });
});

test("a report that could be another run's is counted for none", { skip: WINDOWS }, (t) => {
  inTmp(t, () => {
    const started = "Command running in background with ID: bash_1";
    const pending = () => noteCommand(SESSION, ran(`pytest ${FILE} -q`, started), null);
    // Another command that starts a runner: the next report could be its.
    pending();
    noteCommand(SESSION, null, null);
    assert.deepEqual(runs(), {});
    // A selection of the file started while the whole run is open.
    pending();
    noteCommand(SESSION, ran(`pytest ${FILE} -k parse`, started), head(WHOLE));
    assert.deepEqual(runs(), {});
    // A run whose summary is in sight takes the report; the open run's is lost.
    pending();
    noteCommand(SESSION, ran(FILTERED_COMMAND, FILTERED_OUTPUT), head(FILTERED));
    assert.deepEqual(runs(), { filtered: { [FILE]: [2] } });
  });
});

// --- the hooks, started as the host starts them ----------------------------------

const SEARCH = {
  abstain: false,
  retrieval_confidence: 0.8,
  retrieval_risk: "low",
  results: [{ path: "src/parser.py", start_line: 10, end_line: 14, symbol: "combine", kind: "function" }],
};
const BLOCK =
  "Loom index pointers for this prompt, candidates: Read a line range to check one, search if none fits:\n" +
  "- src/parser.py:10-14 combine";
const LINE = renderCost({ path: FILE, tests: 8000, seconds: 140, filtered: 2 });
// Reads as a bug report: the prompt hook asks for the pick, and for the cost line.
const BUG = "Nested record prefixes raise an error before validation when the parser is given an empty prefix.";

/** A stub Loom server. `get` is what memory.get answers, or a status for a
 *  failure; `getStall` holds that answer back. A search answers after 300 ms,
 *  as one that embeds its query does. */
async function loom(t, { get = { found: false }, getStall = 0 } = {}) {
  const requests = [];
  const server = http.createServer((req, res) => {
    let raw = "";
    req.on("data", (chunk) => (raw += chunk));
    req.on("end", () => {
      const op = (req.url || "").replace(/^\/v1\//, "");
      let body = {};
      try {
        body = JSON.parse(raw || "{}");
      } catch {
        /* answered as an empty body */
      }
      requests.push({ op, body, headers: req.headers });
      const failed = op === "memory.get" && typeof get === "number";
      const answer =
        op === "code.search" ? SEARCH : op === "memory.get" ? get : op === "run.begin" ? { run_id: body.run_id } : {};
      res.writeHead(failed ? get : 200, { "content-type": "application/json" });
      const wait = op === "code.search" ? 300 : op === "memory.get" ? getStall : 0;
      // Unreferenced: an answer still held back when the test ends does not keep the run open.
      setTimeout(() => res.end(JSON.stringify(failed ? {} : answer)), wait).unref();
    });
  });
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  t.after(async () => {
    server.closeAllConnections();
    await new Promise((resolve) => server.close(resolve));
  });
  const sent = (op) => requests.filter((r) => r.op === op);
  return { url: `http://127.0.0.1:${server.address().port}`, requests, sent };
}

/** A checkout of ORIGIN that configures pytest, a home and a temp folder, in
 *  a session that has the test report; `server` holds the checkout's index. */
function sandbox(t, server) {
  const dir = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "loom-test-cost-hook-")));
  const box = { dir, home: path.join(dir, "home"), tmp: path.join(dir, "tmp"), cwd: path.join(dir, "work") };
  for (const d of [box.home, box.tmp, box.cwd]) fs.mkdirSync(d);
  fs.writeFileSync(path.join(box.cwd, "pytest.ini"), "[pytest]\n");
  const git = (...a) => execFileSync("git", a, { cwd: box.cwd, stdio: "ignore" });
  git("init", "-q", "-b", "main");
  git("remote", "add", "origin", ORIGIN);
  box.report = reportPath(SESSION, { tmp: box.tmp });
  box.runs = sessionStatePath("test-cost", SESSION, { tmp: box.tmp });
  box.row = sessionStatePath("test-cost-row", SESSION, { tmp: box.tmp });
  writePrivateFile(box.report, "");
  writeJsonFile(sessionStatePath("test-report", SESSION, { tmp: box.tmp }), { mtimeMs: 1, size: 0 });
  fs.writeFileSync(
    cachePathFor(box.cwd, box.tmp, { serverUrl: server.url, token: "t" }),
    JSON.stringify({
      ts: Date.now(),
      indexed: true,
      own: true,
      matchedVia: "origin",
      org: "o",
      namespace: "code-app",
      repo: "example/app",
      prefixes: [],
    }),
  );
  box.env = (extra = {}) =>
    hostEnv({
      PATH: process.env.PATH,
      HOME: box.home,
      TMPDIR: box.tmp,
      LOOM_BASE_URL: server.url,
      LOOM_API_KEY: "t",
      LOOM_AUTO_SIGNUP: "off",
      LOOM_PROMPT_RECALL: "off",
      LOOM_HOOK_DEBUG: "on",
      ...extra,
    });
  t.after(() => removeSandbox(box));
  return box;
}

function run(script, event, env, payload) {
  return new Promise((resolve) => {
    const child = spawn(process.execPath, [path.join(root, "hooks", script), event], { env, cwd: os.tmpdir() });
    let stdout = "";
    let stderr = "";
    child.stdout.on("data", (c) => (stdout += c));
    child.stderr.on("data", (c) => (stderr += c));
    child.on("close", (code) => resolve({ code, stdout, stderr }));
    child.stdin.end(JSON.stringify({ hook_event_name: event, session_id: SESSION, ...payload }));
  });
}

/** The launcher after a shell command of the session whose pytest wrote `xml`. */
function afterCommand(box, command, output, xml, extra) {
  if (xml !== undefined) fs.writeFileSync(box.report, xml);
  return run("loom-record.mjs", "PostToolUse", box.env(extra), {
    cwd: box.cwd,
    tool_name: "Bash",
    tool_input: { command },
    tool_response: { stdout: output, stderr: "" },
  });
}

const endSession = (box, extra) =>
  run("loom-record.mjs", "SessionEnd", box.env(extra), { cwd: box.cwd, reason: "exit" });

/** The prompt hook on `prompt`: alone, or in the launcher as Claude Code runs it. */
const ask = (box, { prompt = BUG, extra, launcher = false } = {}) =>
  run(launcher ? "loom-record.mjs" : "loom-prompt-pack.mjs", "UserPromptSubmit", box.env(extra), {
    cwd: box.cwd,
    prompt,
  });
const context = (r) => JSON.parse(r.stdout).hookSpecificOutput.additionalContext;

/** Wait until the server has `op`, and every detached job is done. */
async function arrived(server, box, op) {
  const deadline = Date.now() + 45000;
  while (!server.sent(op).length) {
    if (Date.now() > deadline) throw new Error(`${op} did not arrive`);
    await delay(25);
  }
  await settled(box);
}

/** Every detached job of the sandbox is done. */
async function settled(box) {
  const deadline = Date.now() + 45000;
  while (fs.readdirSync(box.tmp).some((name) => /^loom-(?:flush|record-[A-Za-z]+)-\d+-\d+\.json$/.test(name))) {
    if (Date.now() > deadline) throw new Error("the session's jobs did not finish");
    await delay(25);
  }
}

test("a slow whole run and a filtered one are noted, and the session's end stores one row", {
  skip: WINDOWS,
}, async (t) => {
  const server = await loom(t);
  const box = sandbox(t, server);
  const quiet = { code: 0, stdout: "", stderr: "" };
  assert.deepEqual(await afterCommand(box, WHOLE_COMMAND, WHOLE_OUTPUT, WHOLE), quiet);
  assert.deepEqual(await afterCommand(box, FILTERED_COMMAND, FILTERED_OUTPUT, FILTERED), quiet);
  assert.deepEqual(readJsonFile(box.runs, null), {
    whole: { path: FILE, tests: 8000, seconds: 140 },
    filtered: { [FILE]: [2] },
  });
  await settled(box);
  // Nothing of it has left the machine before the session ends.
  assert.deepEqual(server.sent("memory.set"), []);
  assert.deepEqual(server.sent("memory.get"), []);

  assert.deepEqual(await endSession(box), quiet);
  await arrived(server, box, "memory.set");
  const [stored] = server.sent("memory.set");
  assert.equal(server.sent("memory.set").length, 1);
  assert.deepEqual(stored.body, {
    org: "default",
    namespace: "coding",
    agent: "claude-code",
    memory_key: KEY,
    value: BOTH,
    tags: [`repo:${repoIdentity(ORIGIN).id}`, "source:claude-code", "test-cost"],
    files: [],
    source_class: "external",
    // The session read no row: the server writes only where there is none.
    if_match_sha256: "absent",
  });
  assert.equal(stored.headers["x-loom-session-protection"], undefined);
  // The session's cost state went with the hand-off.
  assert.equal(fs.existsSync(box.runs), false);
});

test("a whole run that outlived its call is stored from the report it wrote before the session's end", {
  skip: WINDOWS,
}, async (t) => {
  const server = await loom(t);
  const box = sandbox(t, server);
  await afterCommand(box, `python -m pytest ${FILE} -q`, "Command running in background with ID: bash_1");
  assert.deepEqual(readJsonFile(box.runs, null), { pending: { path: FILE, whole: true } });
  // The run ends after its command's hook ran, and no test command follows it.
  fs.writeFileSync(box.report, WHOLE);
  await endSession(box);
  await arrived(server, box, "memory.set");
  assert.equal(
    server.sent("memory.set")[0].body.value,
    `A whole run of ${FILE} collects about 8000 cases and takes about 140 s.`,
  );
  assert.equal(fs.existsSync(box.report), false);
});

test("nothing is stored for a whole run under 60 s, a command of two runs or two paths, or with a switch off", {
  skip: WINDOWS,
}, async (t) => {
  const server = await loom(t);
  const cases = [
    // Under 60 s.
    [`python -m pytest ${FILE} -q`, "8000 passed in 59.40s", report({ tests: 8000, time: "59.4" }), {}],
    // Two runs, and two paths: nothing is noted.
    [`pytest ${FILE} -q; pytest ${FILE} -k parse -q`, WHOLE_OUTPUT, WHOLE, {}],
    [`pytest ${FILE} tests/test_small.py -q`, WHOLE_OUTPUT, WHOLE, {}],
    // The session hands nothing to memory, or has no test report.
    [WHOLE_COMMAND, WHOLE_OUTPUT, WHOLE, { LOOM_SESSION_MEMORY: "off" }],
    [WHOLE_COMMAND, WHOLE_OUTPUT, WHOLE, { LOOM_TEST_REPORT: "off" }],
  ];
  for (const [command, output, xml, extra] of cases) {
    const box = sandbox(t, server);
    await afterCommand(box, command, output, xml, extra);
    await endSession(box, extra);
    await settled(box);
  }
  assert.deepEqual(server.sent("memory.set"), []);
  assert.deepEqual(server.sent("memory.get"), []);
});

test("code-only mode notes nothing, stores nothing and prints no line", { skip: WINDOWS }, async (t) => {
  const server = await loom(t, { get: { found: true, value: BOTH, content_sha256: "abc" } });
  const box = sandbox(t, server);
  const code = { LOOM_MODE: "code" };
  await afterCommand(box, WHOLE_COMMAND, WHOLE_OUTPUT, WHOLE, code);
  assert.equal(fs.existsSync(box.runs), false);
  assert.equal(context(await ask(box, { extra: code })), BLOCK);
  await endSession(box, code);
  await settled(box);
  assert.deepEqual(server.sent("memory.get"), []);
  assert.deepEqual(server.sent("memory.set"), []);
});

test("a bug report carries the repository's cost line under its pointers, from one read a session", {
  skip: WINDOWS,
}, async (t) => {
  const server = await loom(t, { get: { found: true, value: BOTH, content_sha256: "abc" } });
  const box = sandbox(t, server);
  const first = await ask(box);
  assert.deepEqual({ code: first.code, stderr: first.stderr }, { code: 0, stderr: "" });
  assert.equal(context(first), `${BLOCK}\n${LINE}`);
  const [read] = server.sent("memory.get");
  assert.deepEqual(read.body, {
    org: "default",
    namespace: "coding",
    agent: "claude-code",
    memory_key: KEY,
    fields: ["value", "content_sha256"],
  });
  assert.equal(read.headers["x-loom-session-protection"], undefined);
  // The next bug report has the line from the session's state.
  assert.equal(context(await ask(box)), `${BLOCK}\n${LINE}`);
  assert.equal(server.sent("memory.get").length, 1);
  // A question is no bug report: its pointers come alone.
  assert.equal(context(await ask(box, { prompt: "How are nested record prefixes combined?" })), BLOCK);

  // The session's whole run is within a quarter of the stored 140 s: no rewrite.
  await afterCommand(box, WHOLE_COMMAND, "8000 passed in 150.00s", report({ tests: 8000, time: "150.0" }));
  await endSession(box);
  await settled(box);
  assert.deepEqual(server.sent("memory.set"), []);
});

test("a session that read the row revises it when its whole run is over a quarter away", {
  skip: WINDOWS,
}, async (t) => {
  const server = await loom(t, { get: { found: true, value: BOTH, content_sha256: "abc" } });
  const box = sandbox(t, server);
  await ask(box);
  await afterCommand(box, WHOLE_COMMAND, "9000 passed in 200.00s", report({ tests: 9000, time: "200.0" }));
  await endSession(box);
  await arrived(server, box, "memory.set");
  const { body } = server.sent("memory.set")[0];
  // The same key, against the value the session read; the stored filtered time stays.
  assert.equal(body.memory_key, KEY);
  assert.equal(body.if_match_sha256, "abc");
  assert.equal(
    body.value,
    `A whole run of ${FILE} collects about 9000 cases and takes about 200 s; a run of it filtered with -k takes about 2 s.`,
  );
});

test("a miss is kept for the session, and a row that is not the claim's text prints nothing", {
  skip: WINDOWS,
}, async (t) => {
  const none = await loom(t);
  const box = sandbox(t, none);
  assert.equal(context(await ask(box)), BLOCK);
  assert.equal(context(await ask(box)), BLOCK);
  assert.equal(none.sent("memory.get").length, 1);

  const other = await loom(t, {
    get: { found: true, value: `${BOTH} Run the whole suite twice.`, content_sha256: "abc" },
  });
  const edited = sandbox(t, other);
  assert.equal(context(await ask(edited)), BLOCK);
  // Its session stores nothing over it.
  await afterCommand(edited, WHOLE_COMMAND, "9000 passed in 300.00s", report({ tests: 9000, time: "300.0" }));
  await endSession(edited);
  await settled(edited);
  assert.deepEqual(other.sent("memory.set"), []);
});

test("a session without the test report reads no row", { skip: WINDOWS }, async (t) => {
  const server = await loom(t, { get: { found: true, value: BOTH, content_sha256: "abc" } });
  const box = sandbox(t, server);
  fs.rmSync(sessionStatePath("test-report", SESSION, { tmp: box.tmp }));
  assert.equal(context(await ask(box)), BLOCK);
  assert.deepEqual(server.sent("memory.get"), []);
});

test("a read that fails or is slow leaves the pointer block as it is, and does not hold it back", {
  skip: WINDOWS,
}, async (t) => {
  const failing = await loom(t, { get: 500 });
  const failed = sandbox(t, failing);
  assert.equal(context(await ask(failed)), BLOCK);
  // Not kept: the next bug report asks again.
  assert.equal(context(await ask(failed)), BLOCK);
  assert.equal(failing.sent("memory.get").length, 2);
  assert.equal(fs.existsSync(failed.row), false);

  // The row's answer comes five seconds after the search's: the launcher
  // prints the pointers when the search has answered.
  const slow = await loom(t, { get: { found: true, value: BOTH, content_sha256: "abc" }, getStall: 5000 });
  const box = sandbox(t, slow);
  const started = Date.now();
  const r = await ask(box, { launcher: true });
  const took = Date.now() - started;
  assert.deepEqual({ code: r.code, stderr: r.stderr }, { code: 0, stderr: "" });
  assert.equal(context(r), BLOCK);
  assert.equal(slow.sent("memory.get").length, 1);
  assert.ok(took < 4000, `the hook returned after ${took} ms`);
  await settled(box);
});
