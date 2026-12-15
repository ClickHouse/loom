// The session's run id in its shell: LOOM_RUN_ID, which the
// `prepare-commit-msg` block that `loom git-hook install` adds writes into a
// commit message as a `Loom-Run:` trailer, so a merged pull request names the
// run that made it. The line goes to the file the client names for the
// session's shell (lib/env-file.mjs). Nothing here sends a request.

import { appendEnvLine } from "./env-file.mjs";
import { hookClient } from "./hook-client.mjs";
import { planeEnabled } from "./loom-client.mjs";
import { RUN_ID_RE, runLedgerEnabled, sessionRunId } from "./run-hook.mjs";

/** The line that sets the session's run id in its shell. The caller checks
 *  the id against RUN_ID_RE, which allows no quote, space or newline, so the
 *  shell that reads the file runs nothing of it. */
export const runIdEnvLine = (runId) => `export LOOM_RUN_ID='${runId}'  # loom: session run id`;

/** Set LOOM_RUN_ID in the shell of the session of `payload` to the session's
 *  run id: the one run.begin answered, else `cc-<session id>`, which the
 *  first start exports before any begin. A later start (a resume, a
 *  compaction) that finds another answered id appends it after the derived
 *  one, and the last line wins in the shell. Only under Claude Code, which
 *  names the file, with the run ledger on; not on Windows, where the shell
 *  tool may not read a POSIX shell's file; not for a session that starts off
 *  the record; and not when Claude Code started with LOOM_RUN_ID set, as a
 *  script that begins a run and starts the agent does: the session's commits
 *  then name that run. A hook's environment holds none of the file's lines,
 *  so that variable is never the session's own. True when the file holds the
 *  line. */
export function exportRunId(
  payload,
  { env = process.env, platform = process.platform, client = hookClient(process.argv, env), view = null } = {},
) {
  if (!env.CLAUDE_ENV_FILE || platform === "win32" || client !== "claude-code" || view?.off) return false;
  if (env.LOOM_RUN_ID || !planeEnabled("ledger", env) || !runLedgerEnabled(env)) return false;
  const runId = sessionRunId(payload?.session_id, { client });
  return RUN_ID_RE.test(runId) && appendEnvLine(env.CLAUDE_ENV_FILE, runIdEnvLine(runId));
}
