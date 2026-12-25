// The session's run id in its shell: LOOM_RUN_ID, which the
// `prepare-commit-msg` block that `loom git-hook install` adds writes into a
// commit message as a `Loom-Run:` trailer, so a merged pull request names the
// run that made it. And the root of the session rule (lib/session-protection.mjs),
// which a `claude -p` started from that shell binds at its start. The lines go
// to the file the client names for the session's shell (lib/env-file.mjs).
// Nothing here sends a request.

import { appendEnvLine } from "./env-file.mjs";
import { hookClient } from "./hook-client.mjs";
import { planeEnabled } from "./loom-client.mjs";
import { RUN_ID_RE, runLedgerEnabled, sessionRunId } from "./run-hook.mjs";
import { PROTECTION_ENV, isRootName, protectionName } from "./session-protection.mjs";

// Ends every line this module writes: the last one is the id the shell holds.
const RUN_ID_MARKER = "# loom: session run id";

/** The line that sets the session's run id in its shell. The caller checks
 *  the id against RUN_ID_RE, which allows no quote, space or newline, so the
 *  shell that reads the file runs nothing of it. */
export const runIdEnvLine = (runId) => `export LOOM_RUN_ID='${runId}'  ${RUN_ID_MARKER}`;

/** Set LOOM_RUN_ID in the shell of the session of `payload`. The id is the
 *  one Claude Code started with, when that is a run id: a script that begins
 *  a run and starts the agent exports it, and the session's commits then
 *  name that run. A hook's environment holds none of the file's lines, so
 *  that id is never one this module wrote. Else it is the session's run id:
 *  the one run.begin answered, or `cc-<session id>`, which the first start
 *  exports before any begin. A start (a resume, a compaction) whose id is not
 *  the file's last run id line appends it, and the last line wins in the
 *  shell. Only under Claude Code, which names the file, with the run ledger
 *  on; not on Windows, where the shell tool may not read a POSIX shell's
 *  file, and not for a session that starts off the record. True when the
 *  file's last run id line sets the id. */
export function exportRunId(
  payload,
  { env = process.env, platform = process.platform, client = hookClient(process.argv, env), view = null } = {},
) {
  if (!env.CLAUDE_ENV_FILE || platform === "win32" || client !== "claude-code" || view?.off) return false;
  if (!planeEnabled("ledger", env) || !runLedgerEnabled(env)) return false;
  const inherited = env.LOOM_RUN_ID || "";
  const runId = RUN_ID_RE.test(inherited) ? inherited : sessionRunId(payload?.session_id, { client });
  return RUN_ID_RE.test(runId) && appendEnvLine(env.CLAUDE_ENV_FILE, runIdEnvLine(runId), { marker: RUN_ID_MARKER });
}

// Ends every line exportProtection writes.
const PROTECTION_MARKER = "# loom: session protection root";
/** The line that names a session's protection root in its shell. The caller checks
 *  the value (a root id or UNKEPT_ROOT), so the shell that reads the file runs
 *  nothing of it. */
export const protectionEnvLine = (name) => `export ${PROTECTION_ENV}='${name}'  ${PROTECTION_MARKER}`;

/** Name the session's protection root (protectionName of startProtection's answer)
 *  in its shell, so a child started there (`claude -p`) shares the session's flag;
 *  a start whose state could not be kept names UNKEPT_ROOT, which the child reads
 *  as flagged. Only under Claude Code, which names the file, and not on Windows,
 *  where no root is kept. False when the line is due and the file's last such line
 *  does not name it after: the children would start clean. */
export function exportProtection(
  protection,
  { env = process.env, platform = process.platform, client = hookClient(process.argv, env) } = {},
) {
  const name = protectionName(protection);
  if (!name || !env.CLAUDE_ENV_FILE || platform === "win32" || client !== "claude-code") return true;
  if (!isRootName(name)) return false;
  return appendEnvLine(env.CLAUDE_ENV_FILE, protectionEnvLine(name), { marker: PROTECTION_MARKER });
}

/** What a start whose shell file could not name the root (exportProtection false)
 *  says once for `session`: the children of its shell start with state of their
 *  own, so they do not stop sending when the session does (lib/attention.mjs). */
export const unsharedNotice = (session) => ({
  priority: 2,
  key: `session-protection-unshared:${String(session ?? "").toLowerCase()}`,
  text:
    "Loom could not write CLAUDE_ENV_FILE, so a `claude -p` started from this session's shell does not " +
    "share this session's rule: once this session keeps nothing automatically, such a child may still " +
    "send what it reads.",
  once: true,
  machine: true,
});
