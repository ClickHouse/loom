// Lines in the file the client names for the session's shell (Claude Code's
// CLAUDE_ENV_FILE), whose text the client runs before each shell command of
// the session: the test report's pytest option (lib/test-report.mjs) and the
// session's run id. The run id is LOOM_RUN_ID, which the `prepare-commit-msg`
// block that `loom git-hook install` adds writes into a commit message as a
// `Loom-Run:` trailer, so a merged pull request names the run that made it.
// Nothing here sends a request.

import fs from "node:fs";

import { hookClient } from "./hook-client.mjs";
import { planeEnabled } from "./loom-client.mjs";
import { RUN_ID_RE, runLedgerEnabled, sessionRunId } from "./run-hook.mjs";

/** Append `line` to the shell file `envFile` unless the file holds it already
 *  (the SessionStart hook also runs at a resume and after a compaction), on a
 *  line of its own: true when the file holds the line after. */
export function appendEnvLine(envFile, line) {
  try {
    let held = "";
    try {
      held = fs.readFileSync(envFile, "utf8");
    } catch {
      /* the client has not created it: the line is its first */
    }
    if (!held.includes(line)) fs.appendFileSync(envFile, `${held && !held.endsWith("\n") ? "\n" : ""}${line}\n`);
    return true;
  } catch {
    return false;
  }
}

/** The line that sets the session's run id in its shell. The caller checks
 *  the id against RUN_ID_RE, which allows no quote, space or newline, so the
 *  shell that reads the file runs nothing of it. */
export const runIdEnvLine = (runId) => `export LOOM_RUN_ID='${runId}'  # loom: session run id`;

/** Set LOOM_RUN_ID in the shell of the session of `payload` to the session's
 *  run id: the one run.begin answered, else `cc-<session id>`, which the
 *  first start exports before any begin. Only under Claude Code, which names
 *  the file, with the run ledger on, not on Windows, where the shell tool may
 *  not read a POSIX shell's file, and not for a session that starts off the
 *  record. A `/clear` starts a session with a new id, whose line comes after
 *  the last one: the last one wins in the shell. True when the file holds the
 *  line. */
export function exportRunId(
  payload,
  { env = process.env, platform = process.platform, client = hookClient(process.argv, env), view = null } = {},
) {
  if (!env.CLAUDE_ENV_FILE || platform === "win32" || client !== "claude-code" || view?.off) return false;
  if (!planeEnabled("ledger", env) || !runLedgerEnabled(env)) return false;
  const runId = sessionRunId(payload?.session_id, { client });
  return RUN_ID_RE.test(runId) && appendEnvLine(env.CLAUDE_ENV_FILE, runIdEnvLine(runId));
}
