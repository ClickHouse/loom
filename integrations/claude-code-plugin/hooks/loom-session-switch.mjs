#!/usr/bin/env node
// loom-session-switch — UserPromptSubmit under Codex and a hand-wired client.
//
// Applies a prompt's `loom:` switch (lib/session-switches.mjs) to the session
// record. Codex cannot block a prompt, and its other prompt hooks run beside
// this one, so the answer goes to the agent: its line, then the person's line
// with an instruction to reply with it word for word, and nothing else when
// the prompt was only the switch or must not run (`block`). The hooks beside
// it read the session toward off (`offView`), so none of them sends what an
// `off-record` prompt typed, and none treats an `on-record` as done before
// this hook wrote it.
// While a session is off, every other prompt tells the agent not to call the
// Loom tools: Codex runs the tool hold only once it is trusted, and the
// generic wiring has none. Sends nothing.
//
// Under Claude Code, hooks/loom-record.mjs applies the switch itself.

import { hookClient } from "../lib/hook-client.mjs";
import { planeEnabled, readStdinJson, runHookMain, scheduleExit } from "../lib/loom-client.mjs";
import { switchContext } from "../lib/run-hook.mjs";
import { applyPromptSwitch } from "../lib/session-switches.mjs";

const ONLY = "The user's prompt is only a Loom switch. Reply with this line, word for word, and nothing else: ";
const HELD = "Do not carry out the user's prompt. Reply with this line, word for word, and nothing else: ";
const FIRST = "Start your reply with this line, word for word, then answer the rest of the prompt: ";

async function main() {
  scheduleExit(0);
  if (!planeEnabled("ledger")) return undefined;
  const payload = await readStdinJson();
  const client = hookClient();
  const { sw, person, agent, block } = applyPromptSwitch(payload, {
    client,
    context: () => switchContext(payload, client),
  });
  const lead = !sw.rest ? ONLY : block ? HELD : FIRST;
  const lines = person ? [agent, lead + person] : [agent];
  const context = lines.filter(Boolean).join("\n");
  return context
    ? { hookSpecificOutput: { hookEventName: "UserPromptSubmit", additionalContext: context } }
    : undefined;
}

runHookMain(main);
