#!/usr/bin/env node
// loom-test-report: PostToolUse and PostToolUseFailure on a shell command that
// starts a test runner.
//
// A session that pipes pytest into `tail` sees the totals and not why a test
// failed, and runs the tests again to read it. The SessionStart hook has
// every pytest run of the session write a result file (lib/test-report.mjs);
// when the command just run wrote it, and its visible output names no
// failure's reason, this hook adds a digest of the file to the tool result as
// additionalContext: the totals, the failures grouped by reason, each
// group's first test and where it was raised. At most 700 characters, redacted
// before they are cut. Claude Code runs PostToolUseFailure after a command that
// exits non-zero: the report is read there too, so that it is never left for a
// later command.
//
// A pytest that refuses the option (one started with `-p no:junitxml`) is
// answered once, whatever the command's output shows: the hook removes the
// session's result file, which is what the option's line in the session's
// shell checks for, and notes the refusal, so no later command and no later
// start of the session gets the option.
//
// No request, nothing stored in Loom, a bounded read of one private file, and
// silence on every error. It reads the session's own record of its test runs
// and sends nothing, so it runs in every mode.
//
//   LOOM_TEST_REPORT=off   disable (or the `test_report` install option)

import {
  commandText,
  gitToplevel,
  planeEnabled,
  readStdinJson,
  redactSecrets,
  runHookMain,
  scheduleExit,
} from "../lib/loom-client.mjs";
import {
  digest,
  newReport,
  refuseReport,
  rejectsOption,
  reportContext,
  reportPath,
  seenReport,
  shownAlready,
  testReportOn,
} from "../lib/test-report.mjs";

const ENABLED = planeEnabled("ledger") && testReportOn();
// True of a command the option did not reach too (one run in the sandbox).
const REFUSED =
  "Loom: this command's pytest does not accept the report option Loom added (`--junitxml`), and a run that got it ended with `unrecognized arguments`. The option is removed for the rest of this session: run the command again if it ended that way.";

/** What the session saw of the shell command: its output streams, and the
 *  error text of a call that failed. */
function visibleOutput(payload) {
  const r = payload.tool_response;
  const parts = typeof r === "string" ? [r] : r && typeof r === "object" ? [r.stdout, r.stderr, r.output] : [];
  return [...parts, payload.error].filter((part) => typeof part === "string").join("\n");
}

/** The hook's answer for `payload`, or null. */
function answer(payload) {
  const sessionId = payload.session_id;
  const seen = sessionId ? seenReport(sessionId) : null;
  if (!seen) return null;
  const output = visibleOutput(payload);
  if (rejectsOption(commandText(payload.tool_input), output, reportPath(sessionId))) {
    refuseReport(sessionId);
    return reportContext(payload, REFUSED);
  }
  // Read whatever the output shows: a report left unread would be the next command's.
  const report = newReport(sessionId, seen);
  if (!report || shownAlready(output)) return null;
  const cwd = payload.cwd || process.cwd();
  return reportContext(payload, digest(report.xml, { root: gitToplevel(cwd) || cwd, cwd, redact: redactSecrets }));
}

async function main() {
  const found = ENABLED ? answer(await readStdinJson()) : null;
  scheduleExit(0);
  return found;
}

runHookMain(main);
