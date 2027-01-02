#!/usr/bin/env node
// loom-session-switch — UserPromptSubmit under Codex and a hand-wired client.
//
// Applies a prompt's `loom:` switch (lib/session-switches.mjs) to the session
// record, and runs the action of one that sends something (`loom: save`,
// `loom: work`, `loom: help` in a session bound to a workstream,
// lib/switch-actions.mjs) within its budget. Codex cannot block a prompt, and
// its other prompt hooks run beside this one, so the answer goes to the
// agent: its line, then the person's line with an instruction to reply with
// it word for word ("these lines" for the workstream list), and nothing else
// when the prompt was only the switch or must not run (`relayContext` in
// lib/run-hook.mjs). Every prompt
// reaches the model, so each also carries what the session's earlier saves
// kept (lib/save-report.mjs), once each, and the brief of a workstream the
// session just continued. A prompt the agent answers also carries, once on
// this machine, the notice of a write the session's namespace refused for want
// of a run (derivationNotice in lib/run-citation.mjs), for the agent to relay. The
// hooks beside it read the session toward off (`offView`), so none of them
// sends what an `off-record` prompt typed, and none treats an `on-record` as
// done before this hook wrote it.
// While a session is off, every other prompt tells the agent not to call the
// Loom tools: Codex runs the tool hold only once it is trusted, and the
// generic wiring has none.
//
// Under Claude Code, hooks/loom-record.mjs applies the switch itself; Cline's
// prompt hook (integrations/cline) calls promptSwitchAnswer.

import { hookClient } from "../lib/hook-client.mjs";
import { outsideGitOnly, planeEnabled, readStdinJson, runHookMain, scheduleExit } from "../lib/loom-client.mjs";
import { derivationNotice } from "../lib/run-citation.mjs";
import { relayContext, switchContext } from "../lib/run-hook.mjs";
import { withDueNotices } from "../lib/save-report.mjs";
import { GIT_ONLY_LINE, applyPromptSwitch, offView, protectedPromptNotice } from "../lib/session-switches.mjs";

async function main() {
  if (!planeEnabled("ledger")) return scheduleExit(0);
  // The payload read has its own bound (lib/hook-stdin.mjs), so the exit waits for the parse.
  const payload = await readStdinJson({ exitOutsideGitOnly: false });
  const client = hookClient();
  // git_only: the switch applies, since it is local; nothing else runs and nothing is sent.
  if (outsideGitOnly(payload)) {
    scheduleExit(0);
    const kept = applyPromptSwitch(payload, { client, context: () => ({}) });
    return added(relayContext(kept.action ? { ...kept, person: GIT_ONLY_LINE } : kept, client));
  }
  const switched = applyPromptSwitch(payload, { client, context: () => switchContext(payload, client) });
  let done = switched;
  if (switched.action) {
    // Loaded for an action alone; the exit waits for its budget.
    const { SWITCH_ACTION_MS, runSwitchAction } = await import("../lib/switch-actions.mjs");
    scheduleExit(0, SWITCH_ACTION_MS + 1000);
    done = await runSwitchAction(switched, payload);
  } else scheduleExit(0);
  // Every prompt reaches the model, so what earlier saves kept is due here. The
  // person's line is relayed whole, so the agent's lines stay their own.
  const lines = withDueNotices(payload.session_id, done, { agentKeys: !switched.view.off });
  // Not on a blocked prompt, which the agent answers with the switch's line alone: the
  // notice waits for the next.
  const refused = switched.block ? "" : derivationNotice(payload.session_id, { systemMessage: false })?.line;
  // A session the session rule flagged says so once (lib/session-protection.mjs),
  // unless a switch already answered with that line. offView folds the rule in,
  // which the view of a prompt with no switch does not.
  const kept = switched.block
    ? ""
    : protectedPromptNotice(offView(payload), payload.session_id, { systemMessage: false })?.line;
  const context = [relayContext({ ...switched, ...lines }, client), refused, kept].filter(Boolean).join("\n");
  return added(context);
}

const added = (context) =>
  context ? { hookSpecificOutput: { hookEventName: "UserPromptSubmit", additionalContext: context } } : undefined;

runHookMain(main);
