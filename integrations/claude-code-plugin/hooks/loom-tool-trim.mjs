#!/usr/bin/env node
// loom-tool-trim — Stop hook: keep the descriptions of tools a repository's
// sessions do not call out of the sessions started in its checkout.
//
// With the `tool_trim` option on (or LOOM_TOOL_TRIM), reads the transcript
// from the byte offset the session's last Stop kept, notes which of twelve
// built-in tools the session called, and once the repository's last five
// sessions that called a tool are recorded, names the ones none of them
// called in `permissions.deny` of the project's
// `.claude/settings.local.json` (lib/tool-trim.mjs has the rules). With the
// option off it removes the names Loom added. Claude Code only: the deny
// list is its setting. It sends nothing, so it runs in every mode.

import { planeEnabled, readStdinJson, resolveScope, runHookMain, scheduleExit } from "../lib/loom-client.mjs";
import { claudeCodeHooks } from "../lib/plugin-options.mjs";
import { projectDir, readSession, toolTrimOn, trimAtStop, withdraw } from "../lib/tool-trim.mjs";

const ENABLED = planeEnabled("ledger") && claudeCodeHooks();

async function main() {
  const payload = await readStdinJson();
  const dir = ENABLED ? projectDir(payload) : "";
  if (!dir) {
    scheduleExit(0);
    return;
  }
  if (!toolTrimOn()) withdraw(dir);
  else if (payload.transcript_path && payload.session_id) {
    const session = readSession(payload.transcript_path, payload.session_id);
    // The project's repository, wherever the session's shell has gone since;
    // a checkout with no remote is its own.
    trimAtStop(dir, resolveScope(dir).repo?.id || dir, payload.session_id, session);
  }
  scheduleExit(0);
}

runHookMain(main);
