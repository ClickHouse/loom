// The checks a session's shell calls ran (a test run, a lint), as
// run.progress and run.complete take them, and the session's log of them.
//
// A check is read from what the call printed or from its command. A summary
// line a runner prints names the check and its result (pytest's `1 failed,
// 12 passed in 0.52s`, ruff's `All checks passed!`, mypy's and unittest's last
// lines). A command of the exit-status table (`go test`, `make lint`, a prefix
// LOOM_CHECK_COMMANDS names) is a check whose result is the call's exit
// status, read only where the host tells a pass from a failure and the
// command's last list part runs it with no pipe and no `&`: the status is
// that part's alone. A failure is that part's only where it ran: a part
// joined to it by `&&` may be what failed, unless it only sets up (`cd`,
// `export`, `source`). A command that only reads (`tail` of a saved log) is
// no check, whatever it prints. A check's name never carries the command's
// arguments, since the run's checks are summed up by it.
//
// A check is sent when its call ran (run.progress) and kept in the session's
// `run-checks` log, which SessionEnd sends again with run.complete under the
// same ids: the server stores one row a check id, so the replay adds none.
//
// The summary recognisers are also the session brief's (lib/session-brief.mjs
// imports them): they live here because the launcher loads this module on
// every tool call, and the brief's imports are no part of that path.

import crypto from "node:crypto";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";

import { isErrorEvent } from "./after-tool.mjs";
import { redactHead, redactSecrets } from "./loom-client.mjs";
import {
  LIST_SEPARATORS,
  commandText,
  listParts,
  normalizeToolName,
  programWords,
  readsOnly,
  splitOutsideQuotes,
} from "./shell-command.mjs";
import { startsRunner } from "./test-gate.mjs";
import { visibleOutput } from "./test-report.mjs";
import { readPrivateFile, removeFile, sessionStatePath, writePrivateFile } from "./tmp-state.mjs";

export const CHECKS_PER_CALL = 4;
export const CHECKS_AT_END = 50;
// The output's end the summary lines are read from, and the session brief's
// failing lines.
export const OUTPUT_TAIL = 4000;
// The session's close is kept within this many bytes: its oldest checks are
// left out first, each sent already when it ran.
export const END_BODY_MAX = 60_000;
// The bounds the server takes a check's fields within.
const TEXT_MAX = 300;
const ID_MAX = 64;
const SUBAGENT_MAX = 128;
const PREFIX_MAX = 80;
const DURATION_MAX = 86_400_000;
// A log past this size is rewritten with its newest checks.
const LOG_MAX = 256 * 1024;
// A host's id for the call, which a check's id is made from.
const CALL_ID = /^[\w.:-]{1,50}$/;
// Claude Code's error text for a command it ended at its timeout.
const TIMED_OUT = /^Command timed out after /m;
// What makes a list part's exit status other than its program's: a pipe,
// whose status is its last stage's, or a lone `&`, which sends what is before
// it to the background (`>&`, `&>` and `\&` are none).
const OTHER_STATUS = /\||(?<![&>\\])&(?![&>])/;

// Keep only recognizable runner summaries. Full shell output can contain unrelated data.
// A run of a minute or more ends its time with the clock form: `in 62.27s (0:01:02)`.
// Each runner's failing line is taken with its passing one: a later run whose
// line is not recognised would leave an earlier pass as the last check.
export const CHECK_SUMMARY =
  /^(?:(?:Tests\s+)?(?:\d+ (?:passed|failed|skipped|deselected|xfailed|xpassed|warnings?|errors?)(?:(?:,| \|) \d+ (?:passed|failed|skipped|deselected|xfailed|xpassed|warnings?|errors?))*|no tests ran)(?: \(\d+\))?(?: in [\d.]+s(?: \(\d+:\d\d:\d\d\))?)?|All checks passed[.!]?|Found \d+ errors?\.|Success: no issues found in \d+ source files?|Found \d+ errors? in \d+ files? \(checked \d+ source files?\))$/i;
// unittest ends a run with two lines: `Ran 3 tests in 0.2s`, then `OK` or
// `FAILED (failures=1)`. Neither line alone says a test run ended.
export const UNITTEST = /^Ran \d+ tests? in [\d.]+s\s+(?:OK|FAILED)(?: \([^)\n]*\))?$/gm;
// The checkers whose summary lines CHECK_SUMMARY reads and that are no test
// runner, at a part's start: bare, by a path or through `uv run`, `poetry run`
// or `python -m`. A file path such as `mypy/build.py` is none.
const CHECKER = /^\s*(?:\(\s*)?(?:(?:uv|poetry)\s+run\s+)?(?:\S*\/)?(?:python[\d.]*\s+-m\s+)?(?:mypy|ruff)(?![\w./-])/;
const PART_END = /\n|;|&&|\|\|/g;
const SETS_UP = /^\s*(?:\(\s*)?(?:cd|export|source|\.)\s/;

/** `command` as the shell reads it: a backslash at a line's end joins the
 *  next line. */
const joinedLines = (command) => command.replace(/\\\n/g, " ");

/** Whether a command part starts a check whose summary line CHECK_SUMMARY
 *  reads: a test runner or a checker. */
const startsSummaryCheck = (part) => startsRunner(part) || CHECKER.test(part);

/** The lines of a command's output as a summary is read from them: trimmed,
 *  and pytest's `=` rule around its summary dropped. */
export const outputLines = (text) => text.split(/\r?\n/).map((line) => line.trim().replace(/^=+\s*|\s*=+$/g, ""));

// A session that edits and tests in one command leads it with the edit, and
// the cut then hides the run: a command longer than `max` is shown from its
// first part that starts a check (`startsCheck`: by default a runner or a
// checker), with the `cd`, `export` and `source` parts right before it. A
// command that fits is whole.
// ponytail: parts are cut at every line end, `;`, `&&` and `||`, quoted or
// not, since a heredoc body's apostrophe would open a quote that hides the
// run. So a script line or a part that only names a runner begins the check
// early, a wrapper around a quoted run (`sh -c '...'`) is left out, and a
// long command that leads with a checker CHECKER does not know is shown from
// its runner. The caller cuts the text to `max` either way.
export function runnerPart(command, max, startsCheck = startsSummaryCheck) {
  if (command.length <= max) return command;
  const text = joinedLines(command);
  const starts = [0, ...[...text.matchAll(PART_END)].map((m) => m.index + m[0].length)];
  const parts = text.split(PART_END);
  let at = parts.findIndex((part) => startsCheck(part));
  if (at < 0) return command;
  // `cd pkg &&` at a line's end leaves an empty part before the run.
  while (at > 0 && (!parts[at - 1].trim() || SETS_UP.test(parts[at - 1]))) at -= 1;
  return text.slice(starts[at]).trim();
}

/** A test runner's result from its summary line. */
const testsResult = (line) => {
  if (/\b\d+ failed\b/i.test(line)) return "fail";
  if (/\b\d+ errors?\b/i.test(line)) return "error";
  return /no tests ran/i.test(line) ? "skipped" : "pass";
};

// Which check a CHECK_SUMMARY line is, and its result: the first rule whose
// shape it has, and none for a line no rule claims. vitest leads its counts
// with `Tests`; pytest ends them with its time, else says `no tests ran`. A
// count line with neither is another runner's (Playwright's `2 skipped`).
const SUMMARY_RULES = [
  { name: "ruff", line: /^All checks passed/i, result: () => "pass" },
  { name: "ruff", line: /^Found \d+ errors?\.$/i, result: () => "fail" },
  { name: "mypy", line: /^Success: no issues found/i, result: () => "pass" },
  { name: "mypy", line: /^Found \d+ errors? in /i, result: () => "fail" },
  { name: "vitest", line: /^Tests\s/i, result: testsResult },
  { name: "pytest", line: /\bin [\d.]+s(?: \(\d+:\d\d:\d\d\))?$|^no tests ran/i, result: testsResult },
];

/** unittest's result from its closing lines: `OK`, `FAILED` with failures,
 *  or `FAILED` with errors alone. */
function unittestResult(closing) {
  const verdict = closing.replace(/^Ran [^\n]*\s+/, "");
  if (verdict.startsWith("OK")) return "pass";
  return /\berrors=/.test(verdict) && !/\bfailures=/.test(verdict) ? "error" : "fail";
}

// The commands whose exit status is their check's result, by their leading
// words; a program may be named by its path (`node_modules/.bin/jest`).
// biome's other subcommands (`format`, `init`) check nothing.
const EXIT_CHECKS = [
  "go test",
  "cargo test",
  "npm test",
  "pnpm test",
  "yarn test",
  "bun test",
  "vitest",
  "jest",
  "tsc",
  "eslint",
  "biome check",
  "biome ci",
  "biome lint",
  "make test",
  "make lint",
  "make check",
].map((name) => name.split(" "));
// What a program the table names alone (`tsc`, `jest`) is asked when it runs
// no check: its version or help, or to write its config. After a subcommand
// `-v` may be another flag (`go test -v` is verbose).
const NO_CHECK_ARGS = new Set(["--version", "-v", "--help", "-h", "--init"]);

/** The command prefixes LOOM_CHECK_COMMANDS names, comma-separated, each 1 to
 *  80 characters, as words from their program on (`programWords`, as a
 *  command is read): `npx playwright test` is `playwright test`. A command
 *  that starts with one is a check by its exit status, named by it. */
export function checkCommandsEnv(env = process.env) {
  return String(env.LOOM_CHECK_COMMANDS || "")
    .split(",")
    .map((prefix) => prefix.trim().replace(/\s+/g, " "))
    .filter((prefix) => prefix && prefix.length <= PREFIX_MAX)
    .map(programWords)
    .filter((words) => words.length);
}

const leads = (prefix, words) => prefix.every((word, i) => words[i] === word);

/** The name of the exit-status check the command part runs, "" for none: a
 *  command of the table, else the first of `prefixes` (checkCommandsEnv) its
 *  words start with. */
function exitCheckName(part, prefixes) {
  const words = programWords(part);
  if (!words.length) return "";
  const named = [path.basename(words[0]), ...words.slice(1)];
  const builtIn = EXIT_CHECKS.find((name) => leads(name, named));
  if (builtIn) {
    const args = named.slice(builtIn.length);
    const asksOnly = builtIn.length === 1 && args.length > 0 && args.every((arg) => NO_CHECK_ARGS.has(arg));
    return asksOnly ? "" : builtIn.join(" ");
  }
  return prefixes.find((prefix) => leads(prefix, words))?.join(" ") ?? "";
}

/** Whether `command` starts a check: a test runner (`startsRunner`), a
 *  checker (`CHECKER`) or a command of the exit-status table, in any of its
 *  parts. Without `exits` (the call's status cannot be read) a part of the
 *  table makes none, not even where it starts a runner (`go test`): what
 *  the call ran is then a check only by a summary line, which the caller
 *  reads. Its output is not read: this runs on every tool call's host path. */
export function isCheckCommand(command, env = process.env, { exits = true } = {}) {
  const text = String(command || "");
  if (exits && startsRunner(text)) return true;
  const parts = splitOutsideQuotes(joinedLines(text), [...LIST_SEPARATORS, "|"]);
  if (parts.some((part) => CHECKER.test(part))) return true;
  const prefixes = checkCommandsEnv(env);
  const byStatus = parts.some((part) => exitCheckName(part, prefixes));
  return exits ? byStatus : !byStatus && startsRunner(text);
}

/** The checks the summary lines of `output` name, by name in the order they
 *  first appear: each name's last line counts, unittest's after the others. */
function summaryChecks(output) {
  const found = new Map();
  for (const line of outputLines(output)) {
    if (!CHECK_SUMMARY.test(line)) continue;
    const rule = SUMMARY_RULES.find((r) => r.line.test(line));
    if (rule) found.set(rule.name, { result: rule.result(line), summary: line });
  }
  for (const closing of output.match(UNITTEST) || []) {
    found.set("unittest", { result: unittestResult(closing), summary: closing.replace(/\s+/g, " ") });
  }
  return found;
}

/** The checks the summary lines of the call's output name, none for a
 *  command that only reads: `tail` of a saved log prints an earlier run's
 *  line, and each read would report that run again. */
function printedChecks(command, payload) {
  return readsOnly(command) ? new Map() : summaryChecks(visibleOutput(payload).slice(-OUTPUT_TAIL));
}

/** The call's result as an object, {} for none or a text. */
const responseOf = (payload) =>
  payload.tool_response && typeof payload.tool_response === "object" ? payload.tool_response : {};

/** The exit status the host gave in the call's result, null for none. */
function exitCode(payload) {
  const r = responseOf(payload);
  return r.exit_code ?? r.exitCode ?? null;
}

/** Whether the shell call of `payload` may have run a check, for a report
 *  outside the throttle: its command starts one, or its output's end holds a
 *  summary line (a wrapper such as `just test` printed pytest's). A command
 *  of the exit-status table counts only where its status can be read: the
 *  result carries it, or `statusByEvent` (as in `checksOf`). */
export function ranCheck(payload, { env = process.env, statusByEvent = false } = {}) {
  if (normalizeToolName(payload.tool_name || "") !== "Bash") return false;
  const command = commandText(payload.tool_input);
  const exits = statusByEvent || exitCode(payload) !== null;
  return isCheckCommand(command, env, { exits }) || printedChecks(command, payload).size > 0;
}

/** The last of a command's list parts (`listParts`), whose exit status is
 *  the call's, or "" where OTHER_STATUS makes it another's; quoted text is
 *  the program's arguments. */
function statusPart(parts) {
  const last = parts.at(-1)?.part ?? "";
  return OTHER_STATUS.test(last.replace(/"[^"]*"|'[^']*'/g, "")) ? "" : last;
}

/** Whether the last of a failed call's list parts ran, so that the failure
 *  is its own: not where a part joined to it by `&&` may be what failed
 *  (`npm ci && npm test`), unless each such part only sets up. */
function lastPartRan(parts) {
  for (let i = parts.length - 1; i > 0 && parts[i].sep === "&&"; i -= 1) {
    if (!SETS_UP.test(parts[i - 1].part)) return false;
  }
  return true;
}

/** Whether the call failed, or null where its host does not tell a pass
 *  from a failure. Claude Code (`statusByEvent`) runs PostToolUseFailure for
 *  a command that ended with a non-zero status, so its PostToolUse is a zero
 *  one. Elsewhere only an exit status in the result counts: a failure event
 *  or flag with no status on a passing call (the generic wiring's) would
 *  record a run's failures and never the pass that ends them, and Codex
 *  hands its hooks the output text alone. A command that did not end in the
 *  foreground has no status: one sent to the background, moved there by the
 *  person or at its timeout (`backgroundTaskId`, `timedOutAfterMs`),
 *  interrupted, or ended at its timeout. */
function callFailed(event, payload, statusByEvent) {
  const r = responseOf(payload);
  const stopped = payload.tool_input?.run_in_background || payload.is_interrupt || r.interrupted;
  if (stopped || r.backgroundTaskId || r.timedOutAfterMs || TIMED_OUT.test(String(payload.error || ""))) return null;
  const status = exitCode(payload);
  if (status === null && !statusByEvent) return null;
  return isErrorEvent(event, payload) || (status !== null && Number(status) !== 0);
}

/** The subagent that made the call: its id whole, or "" when redaction would
 *  change it or it is too long to send whole. */
function subagentOf(id) {
  return typeof id === "string" && id.length <= SUBAGENT_MAX && redactSecrets(id) === id ? id : "";
}

const durationOf = (ms) => (Number.isFinite(ms) ? Math.min(DURATION_MAX, Math.max(0, Math.round(ms))) : 0);

/**
 * The checks the shell call of `payload` ran, at most CHECKS_PER_CALL, as
 * run.progress takes them: one a summary line names, and one for the exit
 * status of a command of the table that ends the command with no pipe and no
 * `&`, unless a summary line named it already, and for a failure only where
 * that command ran (`lastPartRan`). `statusByEvent`: the host runs
 * PostToolUseFailure for every command that failed (Claude Code), so a
 * PostToolUse with no status is a pass. Each one's id is the call's
 * (`tool_use_id`, else a hash of the session, the command and `now`) and its
 * place. The command is redacted before it is cut, from its first part that
 * starts a check of either kind, and the summary line read before any
 * redaction, which could take the line with a secret before it.
 */
export function checksOf(
  event,
  payload,
  { env = process.env, now = Date.now(), sessionId = payload.session_id, statusByEvent = false } = {},
) {
  if (normalizeToolName(payload.tool_name || "") !== "Bash") return [];
  const command = commandText(payload.tool_input);
  const found = printedChecks(command, payload);
  const prefixes = checkCommandsEnv(env);
  const parts = listParts(command);
  const last = statusPart(parts);
  const name = last ? exitCheckName(last, prefixes) : "";
  const failed = name && !found.has(name) ? callFailed(event, payload, statusByEvent) : null;
  if (failed !== null && (!failed || lastPartRan(parts))) {
    found.set(name, { result: failed ? "fail" : "pass", summary: "" });
  }
  if (!found.size) return [];
  const ranAt = new Date(now).toISOString();
  const callId = CALL_ID.test(payload.tool_use_id || "")
    ? payload.tool_use_id
    : `h${crypto.createHash("sha256").update(`${sessionId}\n${command}\n${ranAt}`).digest("hex").slice(0, 24)}`;
  const startsCheck = (part) => startsSummaryCheck(part) || exitCheckName(part, prefixes) !== "";
  const sent = runnerPart(redactSecrets(command), TEXT_MAX, startsCheck).slice(0, TEXT_MAX);
  const subagent = subagentOf(payload.agent_id);
  return [...found].slice(0, CHECKS_PER_CALL).map(([check, { result, summary }], i) => ({
    check_id: `${callId}:${i}`.slice(0, ID_MAX),
    name: check,
    command: sent,
    result,
    summary: redactHead(summary, TEXT_MAX).slice(0, TEXT_MAX),
    source: "hook",
    ran_at: ranAt,
    duration_ms: durationOf(payload.duration_ms),
    ...(subagent ? { subagent } : {}),
  }));
}

const logPath = (sessionId, tmp) => sessionStatePath("run-checks", sessionId, { ext: ".jsonl", tmp });
const logText = (checks) => checks.map((c) => `${JSON.stringify(c)}\n`).join("");

/** Keep `checks` in the session's log, as sent, for its close. Best effort:
 *  a check the log lost was still sent when it ran. */
export function appendChecks(sessionId, checks, { tmp = os.tmpdir() } = {}) {
  if (!checks.length) return;
  const file = logPath(sessionId, tmp);
  try {
    writePrivateFile(file, logText(checks), { append: true });
    if (fs.lstatSync(file).size > LOG_MAX) writePrivateFile(file, logText(sessionChecks(sessionId, { tmp })));
  } catch {
    /* not kept: the close sends what the log holds */
  }
}

/** The session's logged checks, one a check id (its last copy), the newest
 *  `max` by `ran_at`, oldest first. */
export function sessionChecks(sessionId, { tmp = os.tmpdir(), max = CHECKS_AT_END } = {}) {
  let text;
  try {
    text = readPrivateFile(logPath(sessionId, tmp));
  } catch {
    return [];
  }
  const byId = new Map();
  for (const line of text.split("\n")) {
    let check;
    try {
      check = JSON.parse(line);
    } catch {
      continue;
    }
    if (typeof check?.check_id !== "string" || !check.check_id || typeof check.name !== "string") continue;
    byId.delete(check.check_id);
    byId.set(check.check_id, check);
  }
  return [...byId.values()].sort((a, b) => String(a.ran_at).localeCompare(String(b.ran_at))).slice(-max);
}

/** Remove the session's log at its end. */
export function endChecks(sessionId, { tmp = os.tmpdir() } = {}) {
  removeFile(logPath(sessionId, tmp));
}

/** `body`, a run.progress or run.complete the server answered with `res`,
 *  without its checks where the run's limit of check ids refused it; null
 *  for any other answer. A refused call wrote nothing, so it goes again
 *  without them: the run's state, or its close, still lands. */
export function withoutRefusedChecks(body, res) {
  if (!body.checks || res.status !== 409 || res.body?.detail?.code !== "RUN_CHECKS_LIMIT") return null;
  const { checks, ...rest } = body;
  return rest;
}

/** `body`, a run.complete, with its oldest checks left out until it is at
 *  most `max` bytes as JSON. */
export function fitChecks(body, max = END_BODY_MAX) {
  if (!body.checks?.length) return body;
  const fitted = { ...body, checks: [...body.checks] };
  while (fitted.checks.length && Buffer.byteLength(JSON.stringify(fitted)) > max) fitted.checks.shift();
  if (!fitted.checks.length) delete fitted.checks;
  return fitted;
}
