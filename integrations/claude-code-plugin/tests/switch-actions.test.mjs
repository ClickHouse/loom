// A switch's action: `loom: save` hands off the session's window and its
// brief at once and answers the person's line, within the action's budget;
// `loom: save "<text>"` writes the text as one memory and answers its key.
// The hand-offs and the post are injected; lib/session-handoff.mjs has the
// hand-offs' own tests.
import "./temp-home.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import crypto from "node:crypto";

import { resolveScope } from "../lib/loom-client.mjs";
import {
  SAVE_HEADERS,
  SAVE_LEASE_WAIT_MS,
  SAVE_TIMEOUT_MS,
  runSwitchAction,
  verbatimKey,
} from "../lib/switch-actions.mjs";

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
      post: async (op, body, opts) => (
        calls.push(["post", op, body, opts]), { status: 0, body: null, code: "ECONNREFUSED" }
      ),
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

const VERBATIM_HINT = ' To keep one sentence as written, type loom: save "<sentence>".';

test("a busy lease answers nothing-to-save aged from the lease", async () => {
  const h = handOffs(() => result("busy", { busySince: NOW - 5 * MIN }));
  assert.deepEqual(await save(h.deps), {
    person: `Loom: nothing to save. Loom took this session's turns 5 minutes ago; they can take a minute to be findable.${VERBATIM_HINT}`,
    agent: "",
    startedId: "",
  });
});

test("an old hand-off drops the findable clause", async () => {
  const at = async (ago) => (await save(handOffs(() => result("nothing", { lastAt: NOW - ago })).deps)).person;
  const ago = (words) => `Loom: nothing to save. Loom took this session's turns ${words} ago`;
  assert.equal(await at(9 * MIN), `${ago("9 minutes")}; they can take a minute to be findable.${VERBATIM_HINT}`);
  assert.equal(await at(10 * MIN), `${ago("10 minutes")}.${VERBATIM_HINT}`);
  // An age spoken as 10 minutes drops it too, so the line never contradicts itself.
  assert.equal(await at(9.5 * MIN), `${ago("10 minutes")}.${VERBATIM_HINT}`);
  assert.equal(await at(3 * 3600_000), `${ago("3 hours")}.${VERBATIM_HINT}`);
});

test("the nothing-to-save line names the verbatim form", async () => {
  const person = (await save(handOffs(() => result("nothing", { lastAt: NOW - MIN })).deps)).person;
  assert.ok(person.endsWith(VERBATIM_HINT), person);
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

// --- loom: save "<text>" ---------------------------------------------------------

const SID = `verbatim-${process.pid}`;
const VPAYLOAD = { session_id: SID, cwd: "/w" };
const TEXT = "Use FINAL only in the admin path";
const verbatim = (text = TEXT, { rest = "", view = VIEW } = {}) => ({
  view,
  action: { kind: "save", sw: { kind: "save", mode: "verbatim", text, typed: 'save "…"', rest } },
});
const ok = (body = {}) => ({ status: 200, body: { status: "active", ...body } });

/** `runSwitchAction` for a verbatim save whose post answers `reply`; the calls it made. */
async function saveText(reply, { text = TEXT, rest, view, env = ON, payload = VPAYLOAD, token = "tok" } = {}) {
  const h = handOffs();
  h.deps.resolveToken = () => token;
  h.deps.post = async (op, body, opts) => (h.calls.push(["post", op, body, opts]), reply);
  const a = await runSwitchAction(verbatim(text, { rest, view }), payload, { env, now: NOW, deps: h.deps });
  return { ...a, calls: h.calls };
}

test("a verbatim save posts one memory.set with the person-said tags, the session's run_id and no extraction call", async () => {
  const scope = resolveScope("/w");
  const view = { ...VIEW, work: { name: "ledger-move", org: scope.org, namespace: scope.namespace, at_ms: 1 } };
  const key = verbatimKey(scope.org, scope.namespace, TEXT);
  const a = await saveText(ok({ memory_key: key }), { view });
  assert.deepEqual(
    a.calls.map(([kind, op]) => [kind, op]),
    [["post", "memory.set"]],
    "no hand-off, no brief",
  );
  const [, , body, opts] = a.calls[0];
  const saveTag = body.tags.at(-1);
  assert.match(saveTag, /^save:[0-9a-f]{12}$/);
  assert.deepEqual(body, {
    org: scope.org,
    namespace: scope.namespace,
    agent: scope.agent,
    session_id: SID,
    run_id: `cc-${SID}`,
    memory_key: key,
    value: TEXT,
    memory_type: "semantic",
    tags: ["source:claude-code", ...scope.tags, "work:ledger-move", "source_role:user", saveTag],
  });
  assert.equal(opts.token, "tok");
  assert.deepEqual(opts.headers, SAVE_HEADERS);
  assert.ok(opts.timeoutMs > 0 && opts.timeoutMs <= 12_000, String(opts.timeoutMs));
  assert.deepEqual(
    [a.person, a.agent, a.startedId],
    [`Loom kept: "${TEXT}" (${key}). Not meant? Ask the agent to delete ${key}.`, "", ""],
  );
  // Without a session id neither id is sent: run_id would store "".
  const none = await saveText(ok(), { payload: { cwd: "/w" } });
  const [, , bare] = none.calls[0];
  assert.deepEqual(["session_id" in bare, "run_id" in bare], [false, false]);
});

test("the key is deterministic per namespace and text", () => {
  const hex = (ns, text) => crypto.createHash("sha1").update(`o|${ns}|${text}`).digest("hex").slice(0, 8);
  const key = verbatimKey("o", "coding", TEXT);
  assert.equal(key, `said_use_final_only_in_the_admin_path_${hex("coding", TEXT)}`);
  assert.equal(verbatimKey("o", "coding", TEXT), key, "a resend restates the same row");
  assert.notEqual(verbatimKey("o", "other", TEXT), key);
  assert.notEqual(verbatimKey("o", "coding", `${TEXT}.`), key);
  // A text with no ASCII letter or digit has no slug.
  assert.equal(verbatimKey("o", "coding", "行IDを変えない"), `said_id_${hex("coding", "行IDを変えない")}`);
  assert.equal(verbatimKey("o", "coding", "行を変えない"), `said_${hex("coding", "行を変えない")}`);
  // The slug is cut to 50 with no trailing "_", so the key fits 64 characters.
  const long = verbatimKey("o", "coding", `${"abcd ".repeat(9)}abcd efgh ijkl`);
  assert.equal(long, `said_${"abcd_".repeat(9)}abcd_${hex("coding", `${"abcd ".repeat(9)}abcd efgh ijkl`)}`);
  assert.ok(long.length <= 64, long);
});

test("a long text's answer shows its first 60 characters and an ellipsis", async () => {
  const text = "x".repeat(59) + "😀yz";
  const a = await saveText(ok({ memory_key: "said_k" }), { text });
  assert.equal(a.person, `Loom kept: "${"x".repeat(59)}😀…" (said_k). Not meant? Ask the agent to delete said_k.`);
});

test("a merged verbatim save names the existing key and offers no delete", async () => {
  const merged = await saveText(ok({ status: "", noop: true, memory_key: "said_x", merged_into_key: "ledger_ids" }));
  assert.equal(merged.person, "Loom already holds this as ledger_ids; nothing new was kept.");
  // A duplicate row is a write: it is the person's to delete.
  const duplicate = await saveText(ok({ status: "duplicate", memory_key: "said_x", duplicate_of: "m1" }));
  assert.equal(duplicate.person, `Loom kept: "${TEXT}" (said_x). Not meant? Ask the agent to delete said_x.`);
});

test("a proposed reply says it waits for review", async () => {
  const review = `Loom kept: "${TEXT}" (said_x); it waits for review. Not meant? Ask the agent to delete said_x.`;
  assert.equal((await saveText(ok({ status: "proposed", memory_key: "said_x" }))).person, review);
  const advised = ok({ memory_key: "said_x", advisories: ["review_required: the namespace reviews writes"] });
  assert.equal((await saveText(advised)).person, review);
});

test("a refused write answers its reason", async () => {
  const blacklisted = {
    status: 409,
    body: { detail: { code: "BLACKLISTED", message: "the namespace refuses this fact" } },
  };
  assert.equal((await saveText(blacklisted)).person, "Loom: not kept: the namespace refuses this fact.");
  assert.equal((await saveText({ status: 429, body: {} })).person, "Loom: not kept: too many requests.");
  assert.equal(
    (await saveText({ status: 403, body: { detail: { code: "FORBIDDEN" } } })).person,
    "Loom: not kept: FORBIDDEN.",
  );
});

test("an unreachable server answers send it again", async () => {
  const again = "Loom could not reach the server; nothing was kept. Send it again.";
  for (const res of [
    { status: 0, body: null, code: "ECONNREFUSED" },
    { status: 0, body: null, code: "TIMEOUT" },
    { status: 502, body: null },
    { status: 200, body: null },
  ]) {
    assert.equal((await saveText(res)).person, again, JSON.stringify(res));
  }
});

test("a secret is never sent", async () => {
  for (const text of [
    "the key is ghp_0123456789abcdefghij0123",
    "password=hunter22 in the admin path",
    "tok is tok-12345678",
  ]) {
    const a = await saveText(ok(), { text, token: "tok-12345678" });
    assert.equal(a.person, "Loom: that text looks like it holds a secret; nothing was kept.", text);
    assert.deepEqual(a.calls, [], text);
  }
});

test("session memory off does not block a verbatim save", async () => {
  const a = await saveText(ok({ memory_key: "said_x" }), { env: { LOOM_SESSION_MEMORY: "off" } });
  assert.match(a.person, /^Loom kept: "/);
  // The memory plane off, or no token, does.
  for (const [env, token] of [
    [{ LOOM_MODE: "code" }, "tok"],
    [ON, ""],
  ]) {
    const off = await saveText(ok(), { env, token });
    assert.equal(off.person, "Loom: session memory is off here, so nothing was saved.", JSON.stringify(env));
    assert.deepEqual(off.calls, []);
  }
});

test("a verbatim save with lines after it ends its line with the resend sentence", async () => {
  const held = " Your other lines were not run; send them again without the save line.";
  const kept = await saveText(ok({ memory_key: "said_x" }), { rest: "fix the bug" });
  assert.equal(kept.person, `Loom kept: "${TEXT}" (said_x). Not meant? Ask the agent to delete said_x.${held}`);
  const h = handOffs();
  h.deps.post = async () => {
    throw new Error("boom");
  };
  const thrown = await runSwitchAction(verbatim(TEXT, { rest: "fix the bug" }), VPAYLOAD, { env: ON, deps: h.deps });
  assert.equal(thrown.person, `Loom: not kept: plugin error.${held}`);
});
