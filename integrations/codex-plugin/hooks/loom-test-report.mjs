#!/usr/bin/env node
// loom-test-report: PostToolUse on a shell command that starts a test runner.
//
// A session that pipes pytest into `tail` sees the totals and not why a test
// failed, and runs the tests again to read it. The SessionStart hook has
// every pytest run of the session write a result file (lib/test-report.mjs);
// when the command just run wrote it, and its visible output names no
// failure's reason, this hook adds a digest of the file to the tool result as
// additionalContext: the totals, the failures grouped by reason, each
// group's first test and where it was raised. At most 700 characters, redacted
// before they are cut.
//
// A pytest that refuses the option (one started with `-p no:junitxml`) is
// answered once: the hook removes the session's result file, which is what
// the option's line in the session's shell checks for, so no later command
// gets the option.
//
// No request, nothing stored in Loom, a bounded read of one private file, and
// silence on every error. It reads the session's own record of its test runs
// and sends nothing, so it runs in every mode.
//
//   LOOM_TEST_REPORT=off   disable (or the `test_report` install option)

import {
  gitToplevel,
  planeEnabled,
  readStdinJson,
  redactSecrets,
  runHookMain,
  scheduleExit,
} from "../lib/loom-client.mjs";
import { advicePayload } from "../lib/test-gate.mjs";
import {
  digest,
  endReport,
  newReport,
  rejectsOption,
  reportPath,
  seenReport,
  shownAlready,
  testReportOn,
} from "../lib/test-report.mjs";

const ENABLED = planeEnabled("ledger") && testReportOn();
const REFUSED =
  "Loom: this pytest does not accept the report option Loom added; it is removed for the rest of this session. Run the command again.";

/** What the session saw of a shell command: its output streams as text. */
function visibleOutput(response) {
  if (typeof response === "string") return response;
  if (!response || typeof response !== "object") return "";
  return [response.stdout, response.stderr, response.output].filter((part) => typeof part === "string").join("\n");
}

/** The hook's answer for `payload`, or null. */
function answer(payload) {
  const sessionId = payload.session_id;
  const seen = sessionId ? seenReport(sessionId) : null;
  if (!seen) return null;
  const output = visibleOutput(payload.tool_response);
  if (rejectsOption(output, reportPath(sessionId))) {
    endReport(sessionId);
    return advicePayload(REFUSED);
  }
  const report = newReport(sessionId, seen);
  if (!report || shownAlready(output)) return null;
  const cwd = payload.cwd || process.cwd();
  return advicePayload(digest(report.xml, { root: gitToplevel(cwd) || cwd, cwd, redact: redactSecrets }));
}

async function main() {
  const found = ENABLED ? answer(await readStdinJson()) : null;
  scheduleExit(0);
  return found;
}

runHookMain(main);
