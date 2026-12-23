// The one gate every hook asks before it reads memory, and the hooks that ask it.
import "./temp-home.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import { mayRecall, noRecallAgents } from "../lib/recall-gate.mjs";

const ON = { off: false, noRecall: null };
const why = (kind, payload = {}, env = {}, view = ON) => mayRecall({ env, payload, kind, view }).why;

test("a hook asks memory unless the mode, the session, the prompt, the option or the agent says no, in that order", () => {
  const env = { LOOM_MODE: "code", LOOM_PROMPT_CONTEXT: "off", LOOM_NO_RECALL_AGENTS: "all" };
  const view = { off: true, noRecall: { turn: "p1" } };
  const payload = { hook_event_name: "SubagentStart", agent_id: "a1", agent_type: "verifier" };
  const ask = () => mayRecall({ env, payload, kind: "subagent", view });
  // Every reason holds at first; each step takes the one just named away.
  for (const [reason, clear] of [
    ["plane", () => delete env.LOOM_MODE],
    ["off_record", () => (view.off = false)],
    ["no_recall", () => (view.noRecall = null)],
    ["context_off", () => delete env.LOOM_PROMPT_CONTEXT],
    ["agent", () => delete env.LOOM_NO_RECALL_AGENTS],
  ]) {
    assert.deepEqual(ask(), { ok: false, why: reason });
    clear();
  }
  assert.deepEqual(ask(), { ok: true, why: "" });
});

test("the prompt's context off leaves a file's memory and the primer, and a no-recall prompt leaves the primer", () => {
  const off = { LOOM_PROMPT_CONTEXT: "off" };
  const noRecall = { off: false, noRecall: { turn: "p1" } };
  for (const [kind, contextOff, underNoRecall] of [
    ["start", "", ""],
    ["file", "", "no_recall"],
    ["subagent", "context_off", "no_recall"],
    ["error", "context_off", "no_recall"],
  ]) {
    assert.equal(why(kind, {}, off), contextOff, kind);
    assert.equal(why(kind, {}, {}, noRecall), underNoRecall, kind);
  }
  // A prompt is judged by its own switch line, whatever name the host gives the event.
  for (const kind of ["prompt", "topic"]) {
    assert.equal(why(kind, { prompt: "why does this fail?" }, off), "context_off");
    assert.equal(why(kind, { prompt: "loom: no-recall\nwhy does this fail?" }), "no_recall");
    assert.equal(why(kind, { prompt: "why does this fail?" }), "");
  }
});

test("a subagent is memory-free by its whole type in any case, or by `all`; the main thread never is", () => {
  const listed = { LOOM_NO_RECALL_AGENTS: " Code-Reviewer , my-plugin:reviewer,," };
  const all = { LOOM_NO_RECALL_AGENTS: "all" };
  for (const [payload, named, every] of [
    [{ agent_id: "a1", agent_type: "code-reviewer" }, "agent", "agent"],
    [{ agent_id: "a1", agent_type: "Code-Reviewer" }, "agent", "agent"],
    [{ agent_id: "a1", agent_type: "my-plugin:reviewer" }, "agent", "agent"],
    [{ agent_id: "a1", agent_type: "reviewer" }, "", "agent"],
    [{ agent_id: "a1" }, "", "agent"],
    // A main thread started as an agent type names the type alone.
    [{ agent_type: "code-reviewer" }, "", ""],
    [{}, "", ""],
  ]) {
    assert.equal(why("file", payload, listed), named, JSON.stringify(payload));
    assert.equal(why("file", payload, all), every, JSON.stringify(payload));
  }
  // A subagent's start is one, with an id or without.
  assert.equal(why("subagent", { agent_type: "code-reviewer" }, listed), "agent");
});

test("LOOM_NO_RECALL_AGENTS outranks the option, a blank one does not, and `none` clears it", () => {
  const option = { CLAUDE_PLUGIN_OPTION_NO_RECALL_AGENTS: "Verifier" };
  assert.deepEqual([...noRecallAgents({})], []);
  assert.deepEqual([...noRecallAgents(option)], ["verifier"]);
  assert.deepEqual([...noRecallAgents({ ...option, LOOM_NO_RECALL_AGENTS: " " })], ["verifier"]);
  assert.deepEqual([...noRecallAgents({ ...option, LOOM_NO_RECALL_AGENTS: "a, B" })], ["a", "b"]);
  const cleared = { ...option, LOOM_NO_RECALL_AGENTS: "none" };
  assert.equal(why("subagent", { agent_type: "verifier" }, option), "agent");
  assert.equal(why("subagent", { agent_type: "verifier" }, cleared), "");
});

test("every hook that reads memory asks the gate", () => {
  const READS =
    /"context\.pack"|\b(?:lookupFileContext|askVocabulary|ROW_LINES|savedBriefsLine|userCorrectionsReply|workPointerProvider|offerFor)\b/;
  const UNGATED = [
    // Offers come in code mode too: lib/pr-offer.mjs asks `memoryFree` alone (pr-offer.test.mjs).
    "loom-pr-offer.mjs",
    // A session starts in the main thread, which no agent type makes memory-free.
    "loom-session-start.mjs",
  ];
  const hooks = new URL("../hooks/", import.meta.url);
  const source = (name) => fs.readFileSync(new URL(name, hooks), "utf8");
  const readers = fs.readdirSync(hooks).filter((name) => name.endsWith(".mjs") && READS.test(source(name)));
  assert.ok(readers.length > UNGATED.length, `found only ${readers}; the scan is broken`);
  assert.deepEqual(
    readers.filter((name) => !source(name).includes("mayRecall({")),
    UNGATED,
  );
});
