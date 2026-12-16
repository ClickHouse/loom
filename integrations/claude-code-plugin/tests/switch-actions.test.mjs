// A switch's action: `loom: save` hands off the session's window and its
// brief at once and answers the person's line, within the action's budget.
// The hand-offs are injected; lib/session-handoff.mjs has their own tests.
import "./temp-home.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";

import { SAVE_HEADERS, SAVE_LEASE_WAIT_MS, SAVE_TIMEOUT_MS, runSwitchAction } from "../lib/switch-actions.mjs";

const NOW = 1_800_000_000_000;
const MIN = 60_000;
const VIEW = { off: false, spans: [] };
const PAYLOAD = { session_id: "s1", transcript_path: "/t.jsonl", cwd: "/w" };
const SAVE = { view: VIEW, action: { kind: "save", sw: { kind: "save", mode: "window" } } };
const ON = { LOOM_SESSION_MEMORY: "on" };
const result = (status, extra = {}) => ({
  status,
  turns: 0,
  offLeftOut: false,
  lastAt: null,
  busySince: null,
  id: "",
  ...extra,
});

/** Hand-offs that answer `memory` and record each call, in order. */
function handOffs(memory = (opts) => result("sent", { turns: 6, id: opts.id })) {
  const calls = [];
  return {
    calls,
    deps: {
      memoryHandOff: async (trigger, payload, opts) => (calls.push(["memory", trigger, payload, opts]), memory(opts)),
      briefHandOff: async (trigger, payload, opts) => (calls.push(["brief", trigger, payload, opts]), result("sent")),
      resolveToken: () => "tok",
    },
  };
}

const save = (deps, { env = ON, budgetMs } = {}) =>
  runSwitchAction(SAVE, PAYLOAD, { env, now: NOW, deps, ...(budgetMs && { budgetMs }) });

test("a sent save answers the turn count and tags the window save:<id>", async () => {
  const h = handOffs();
  const a = await save(h.deps);
  const [, trigger, payload, opts] = h.calls[0];
  assert.deepEqual([trigger, payload], ["save", PAYLOAD]);
  assert.match(opts.id, /^[0-9a-f]{12}$/);
  assert.deepEqual(opts, {
    view: VIEW,
    id: opts.id,
    extraTags: [`save:${opts.id}`],
    defer: false,
    timeoutMs: SAVE_TIMEOUT_MS,
    headers: { "x-loom-hook-name": "loom-save" },
    leaseWaitMs: SAVE_LEASE_WAIT_MS,
  });
  assert.deepEqual(a, {
    person: "Loom: saving this session's last 6 turns now. Loom reports what was kept at your next prompt.",
    agent: "",
    startedId: opts.id,
  });
  assert.notEqual((await save(handOffs().deps)).startedId, opts.id, "each save has its own id");
});

test("off-record turns left out add the parenthesis", async () => {
  const h = handOffs((opts) => result("sent", { turns: 9, offLeftOut: true, id: opts.id }));
  assert.equal(
    (await save(h.deps)).person,
    "Loom: saving this session's last 9 turns now (off-the-record turns left out). Loom reports what was kept at your next prompt.",
  );
});

test("a busy lease answers nothing-to-save aged from the lease", async () => {
  const h = handOffs(() => result("busy", { busySince: NOW - 5 * MIN }));
  assert.deepEqual(await save(h.deps), {
    person:
      "Loom: nothing to save. Loom took this session's turns 5 minutes ago; they can take a minute to be findable.",
    agent: "",
    startedId: "",
  });
});

test("an old hand-off drops the findable clause", async () => {
  const at = (ago) => save(handOffs(() => result("nothing", { lastAt: NOW - ago })).deps);
  assert.equal(
    (await at(9 * MIN)).person,
    "Loom: nothing to save. Loom took this session's turns 9 minutes ago; they can take a minute to be findable.",
  );
  assert.equal((await at(10 * MIN)).person, "Loom: nothing to save. Loom took this session's turns 10 minutes ago.");
  // An age spoken as 10 minutes drops it too, so the line never contradicts itself.
  assert.equal((await at(9.5 * MIN)).person, "Loom: nothing to save. Loom took this session's turns 10 minutes ago.");
  assert.equal((await at(3 * 3600_000)).person, "Loom: nothing to save. Loom took this session's turns 3 hours ago.");
});

test("no hand-off yet and too few turns answers the fewer-than-2-turns line", async () => {
  const h = handOffs(() => result("nothing"));
  assert.equal((await save(h.deps)).person, "Loom: nothing to save yet; this session has fewer than 2 turns.");
});

test("session memory off answers the memory-off line and hands nothing off", async () => {
  const off = "Loom: session memory is off here, so nothing was saved.";
  for (const [env, token] of [
    [{ LOOM_SESSION_MEMORY: "off" }, "tok"],
    [{ LOOM_MODE: "code" }, "tok"],
    [ON, ""],
  ]) {
    const h = handOffs();
    h.deps.resolveToken = () => token;
    assert.deepEqual(await save(h.deps, { env }), { person: off, agent: "", startedId: "" }, JSON.stringify(env));
    assert.deepEqual(h.calls, []);
  }
});

test("the brief moves with the save under trigger stop", async () => {
  // After the memory hand-off, whatever it answered; its own wire trigger is stop (session-handoff).
  for (const memory of [(opts) => result("sent", { turns: 2, id: opts.id }), () => result("nothing")]) {
    const h = handOffs(memory);
    await save(h.deps);
    assert.deepEqual(
      h.calls.map(([kind, trigger]) => [kind, trigger]),
      [
        ["memory", "save"],
        ["brief", "save"],
      ],
    );
    assert.deepEqual(h.calls[1][3], { view: VIEW, headers: SAVE_HEADERS });
  }
  const h = handOffs();
  await save(h.deps, { env: { ...ON, LOOM_SESSION_BRIEF: "off" } });
  assert.deepEqual(
    h.calls.map(([kind]) => kind),
    ["memory"],
  );
});

test("the action ends within the budget", async () => {
  const h = handOffs(() => new Promise(() => {}));
  const t0 = Date.now();
  const a = await save(h.deps, { budgetMs: 100 });
  assert.ok(Date.now() - t0 < 1000, "answered by the budget");
  assert.equal(
    a.person,
    "Loom: the save failed (could not start the hand-off). Loom tries those turns again at this session's next capture; type loom: save to retry now.",
  );
  assert.deepEqual(
    h.calls.map(([kind]) => kind),
    ["memory"],
    "no brief starts past the budget",
  );
});

test("a spawn that failed, or a throw, answers the failed line", async () => {
  const failed = await save(handOffs(() => result("failed")).deps);
  assert.match(failed.person, /^Loom: the save failed \(could not start the hand-off\)\./);
  const thrown = await save(
    handOffs(() => {
      throw new Error("boom");
    }).deps,
  );
  assert.match(thrown.person, /^Loom: the save failed \(plugin error\)\./);
  assert.equal(thrown.startedId, "");
});
