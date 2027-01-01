const assert = require("node:assert/strict");
const { afterEach, mock, test } = require("node:test");
const { Agent } = require("@clickhouse/loom");
const { HumanMessage, AIMessage } = require("@langchain/core/messages");
const { Loom } = require("../dist/nodes/Loom/Loom.node.js");
const { LoomMemory } = require("../dist/nodes/LoomMemory/LoomMemory.node.js");
const { LoomChatHistory, PROTECTED_MESSAGE } = require("../dist/nodes/LoomMemory/LoomChatHistory.js");
const { PROTECTION_REFRESH_MS, PROTECTION_RETENTION_MS, workflowProtection } = require("../dist/nodes/client.js");

afterEach(() => mock.restoreAll());

// A write the server refuses for declaring nothing when its token read nothing.
const UNDECLARED = {
  code: "VALIDATION_FAILED",
  message: "Declare what the write came from.",
  reason: "derivation_required",
  namespaces: [],
};

// `refusal`: what each memory.set that sends no `labels` is refused with. `mirrored`: the ops
// whose answers carry `mirrored`, as an answer that served per-item content does. `keptFor`:
// the user each memory.set is kept for, as Loom keeps a save that drew on per-item content for
// its person: the row is filed under that user, and the reads serve it under any user they
// name, as the server serves an automatic read its token's own kept rows, unless they send
// `include_per_item: false`, which serves no kept row under any user.
function harness({ unserved = 0, cap = 500, kept, keptFor, refusal = null, mirrored = [] } = {}) {
  const rows = new Map();
  const calls = [];
  const warnings = [];
  const executionLog = [];
  // The workflow's static data, which every execution of an active workflow shares.
  const staticData = {};
  const key = (body, user = body.user_id) =>
    JSON.stringify([body.org, body.namespace, body.agent, user, body.session_id, body.memory_key]);
  // Whether a read takes a row: a kept one unless it sends `false`, any other under its user.
  const takes = (body, row) => (row.kept ? body.include_per_item !== false : row.user_id === body.user_id);
  const fetch = async (url, options) => {
    const body = JSON.parse(options.body);
    const op = String(url).split("/v1/")[1];
    const headers = new Headers(options.headers);
    calls.push({ op, body, read: headers.get("X-Loom-Read"), build: headers.get("X-Loom-SDK") });
    let output = {};
    if (op === "memory.set") {
      if (refusal && !("labels" in body)) return new Response(JSON.stringify({ detail: refusal }), { status: 422 });
      const user = keptFor ?? body.user_id;
      rows.set(key(body, user), { ...body, user_id: user, kept: keptFor !== undefined, value: JSON.parse(body.value) });
      const filed = keptFor ? { withheld: { kept_in: { namespace: body.namespace, user_id: keptFor } } } : {};
      output = {
        memory_id: key(body, user),
        ...("labels" in body ? { label_checked: true } : {}),
        ...(kept ? { withheld: kept } : filed),
      };
    } else if (op === "memory.list") {
      const mine = [...rows.values()].filter(
        (r) =>
          r.org === body.org &&
          r.namespace === body.namespace &&
          r.agent === body.agent &&
          takes(body, r) &&
          r.session_id === body.session_id &&
          r.memory_key.startsWith(body.prefix),
      );
      const scanned = [...Array.from({ length: unserved }, () => null), ...mine.reverse()];
      const limit = Math.min(cap, body.limit);
      const page = scanned.slice(body.offset, body.offset + limit).filter(Boolean);
      output = {
        entries: page.map((r) => {
          const text = JSON.stringify(r.value);
          return {
            memory_key: r.memory_key,
            value: text.slice(0, 2048),
            value_truncated: text.length > 2048,
          };
        }),
        truncated: body.offset + limit < scanned.length,
      };
    } else if (op === "memory.get") {
      const users = keptFor ? [body.user_id, keptFor] : [body.user_id];
      const held = users.map((user) => rows.get(key(body, user))).find((row) => row && takes(body, row));
      output = held ? { found: true, value: held.value } : { found: false };
    } else if (op === "memory.delete") {
      rows.delete(key(body));
      output = { deleted: true };
    } else if (op === "memory.search") {
      output = { entries: [{ memory_key: "seat", value: "aisle" }], abstain: false };
    } else if (op === "knowledge.search") {
      output = { entries: [{ title: "Travel", content: "Aisle seats" }] };
    }
    if (mirrored.includes(op)) output = { mirrored: true, ...output };
    return new Response(JSON.stringify(output), { status: 200 });
  };
  mock.method(globalThis, "fetch", fetch);
  const agent = new Agent("org", "ns", "n8n", { baseUrl: "http://loom.test", logLevel: "off" });
  const reader = new Agent("org", "ns", "n8n", {
    baseUrl: "http://loom.test",
    logLevel: "off",
    headers: { "X-Loom-Read": "automatic" },
  });
  const protection = workflowProtection({ getWorkflowStaticData: () => staticData });
  const reads = (perItem = "own") => ({
    reader,
    node: { name: "Loom", typeVersion: 1 },
    itemIndex: 0,
    perItem,
    warn: (message) => warnings.push(message),
    protection,
  });
  const context = (params = {}, overrides = {}) => ({
    getCredentials: async () => ({ baseUrl: "http://loom.test", apiKey: "test-token" }),
    getNodeParameter: (name) =>
      ({
        org: "org",
        namespace: "ns",
        agent: "n8n",
        userId: "alice",
        sessionId: "trip",
        contextWindowLength: 2,
        ...params,
      })[name],
    getWorkflow: () => ({ id: "wf1" }),
    getWorkflowStaticData: () => staticData,
    getInputData: () => [{ json: {} }],
    getNode: () => ({ name: "Loom", typeVersion: 1 }),
    continueOnFail: () => false,
    logger: { warn: (message) => warnings.push(message) },
    addInputData: (type, data) => {
      executionLog.push(["input", type, data]);
      return { index: executionLog.length - 1 };
    },
    addOutputData: (type, index, data) => executionLog.push(["output", type, index, data]),
    ...overrides,
  });
  return { agent, reads, rows, calls, warnings, executionLog, context, staticData };
}

test("history keeps repeats and long messages in order across server-capped filtered pages", async () => {
  const { agent, reads } = harness({ unserved: 3, cap: 2 });
  const history = new LoomChatHistory(agent, "trip", "alice", reads());
  const messages = [new HumanMessage("hi"), new AIMessage("x".repeat(5000)), new HumanMessage("hi")];
  for (const message of messages) await history.addMessage(message);
  const resumed = new LoomChatHistory(agent, "trip", "alice", reads());
  const got = await resumed.getMessages();
  assert.deepEqual(
    got.map((m) => [m.getType(), m.content]),
    messages.map((m) => [m.getType(), m.content]),
  );
});

test("clearing a conversation leaves other users and sessions intact", async () => {
  const { agent, reads } = harness();
  const mine = new LoomChatHistory(agent, "trip", "alice", reads());
  const otherUser = new LoomChatHistory(agent, "trip", "bob", reads());
  const otherSession = new LoomChatHistory(agent, "another", "alice", reads());
  for (const history of [mine, otherUser, otherSession]) await history.addMessage(new HumanMessage("hi"));
  await mine.clear();
  assert.deepEqual(await mine.getMessages(), []);
  assert.equal((await otherUser.getMessages())[0].content, "hi");
  assert.equal((await otherSession.getMessages())[0].content, "hi");
});

test("clearing lists the turns as Per-Item Content says", async () => {
  const { agent, reads, calls } = harness();
  const history = new LoomChatHistory(agent, "trip", "alice", reads(false));
  await history.addMessage(new HumanMessage("hi"));
  calls.length = 0;
  await history.clear();
  // Clearing deletes only what the listing at None served.
  assert.deepEqual(
    calls.map((c) => [c.op, c.read, c.body.include_per_item]),
    [
      ["memory.list", "automatic", false],
      ["memory.delete", null, undefined],
    ],
  );
});

test("the real framework memory saves turns and returns its configured window after resumption", async () => {
  const { context, rows } = harness();
  const node = new LoomMemory();
  const { response: memory } = await node.supplyData.call(context({ contextWindowLength: 1 }), 0);
  await memory.saveContext({ input: "first" }, { output: "one" });
  await memory.saveContext({ input: "second" }, { output: "two" });
  const { response: resumed } = await node.supplyData.call(context({ contextWindowLength: 1 }), 0);
  assert.deepEqual(
    (await resumed.loadMemoryVariables({ input: "third" })).chat_history.map((m) => m.content),
    ["second", "two"],
  );
  assert.equal(rows.size, 4);
  const { response: otherWorkflow } = await node.supplyData.call(
    context({}, { getWorkflow: () => ({ id: "wf2" }) }),
    0,
  );
  assert.deepEqual((await otherWorkflow.loadMemoryVariables({})).chat_history, []);
});

test("the history reads its own turns back as automatic reads and saves them unmarked", async () => {
  const { context, calls } = harness();
  const node = new LoomMemory();
  for (const [perItem, sent] of [
    [undefined, "own"],
    ["own", "own"],
    ["none", false],
    ["all", true],
  ]) {
    calls.length = 0;
    const { response: memory } = await node.supplyData.call(context({ perItem, sessionId: String(perItem) }), 0);
    await memory.saveContext({ input: "x".repeat(5000) }, { output: "one" });
    await memory.loadMemoryVariables({});
    const marks = calls.map((c) => [c.op, c.read, c.body.include_per_item]);
    assert.deepEqual(marks, [
      ["memory.set", null, undefined],
      ["memory.set", null, undefined],
      ["memory.list", "automatic", sent],
      ["memory.get", "automatic", sent],
    ]);
  }
});

test("a turn kept where the history does not read it is reported, and one kept where it reads is not", async () => {
  const kept = {
    kept_in: { namespace: "personal", user_id: "alice" },
    ways_forward: [{ route: "label_person_writes", change: "label the person's writes" }],
  };
  const { context, warnings, executionLog } = harness({ kept });
  const { response: memory } = await new LoomMemory().supplyData.call(context(), 0);
  await memory.saveContext({ input: "first" }, { output: "one" });
  const message =
    "Loom Chat Memory: 1 saved row was kept in namespace 'personal' under user 'alice', a scope it does " +
    "not read back; ways forward: label_person_writes (label the person's writes)";
  assert.deepEqual(warnings, [message, message]);
  // Each one is in the execution's memory log too.
  assert.deepEqual(executionLog.slice(0, 2), [
    ["input", "ai_memory", [[{ json: { action: "saveContext" } }]]],
    ["output", "ai_memory", 0, [[{ json: { action: "saveContext", warning: message } }]]],
  ]);
  // Under another user than the history's, in its namespace: under None its reads take no
  // turn filed under another user, and under Own Only and All Readable, made on the client's
  // own, they serve the token's own kept turn whatever user they name.
  const elsewhere = { kept_in: { namespace: "ns", user_id: "alice@example.com" } };
  const person = harness({ kept: elsewhere });
  const { response: other } = await new LoomMemory().supplyData.call(person.context({ perItem: "none" }), 0);
  await other.saveContext({ input: "first" }, { output: "one" });
  assert.match(person.warnings[0], /^Loom Chat Memory: 1 saved row was kept in namespace 'ns' under user 'alice@/);
  for (const perItem of [undefined, "own", "all"]) {
    const reads = harness({ kept: elsewhere });
    const { response: readable } = await new LoomMemory().supplyData.call(reads.context({ perItem }), 0);
    await readable.saveContext({ input: "first" }, { output: "one" });
    assert.deepEqual([perItem, reads.warnings, reads.executionLog], [perItem, [], []]);
  }
  const here = harness({ kept: { kept_in: { namespace: "ns", user_id: "alice" } } });
  const { response: same } = await new LoomMemory().supplyData.call(here.context(), 0);
  await same.saveContext({ input: "first" }, { output: "one" });
  assert.deepEqual([here.warnings, here.executionLog], [[], []]);
  // Under None its reads serve no kept turn, even one kept under the history's own user.
  const none = harness({ kept: { kept_in: { namespace: "ns", user_id: "alice" } } });
  const { response: unread } = await new LoomMemory().supplyData.call(none.context({ perItem: "none" }), 0);
  await unread.saveContext({ input: "first" }, { output: "one" });
  assert.match(none.warnings[0], /^Loom Chat Memory: 1 saved row was kept in namespace 'ns' under user 'alice'/);
});

test("a turn kept for the token's person is read back under Own Only and All Readable, and under None not at all", async () => {
  // Kept under the person's user, or under the history's own.
  for (const keptFor of ["alice@example.com", "alice"]) {
    for (const [perItem, back] of [
      [undefined, true],
      ["own", true],
      ["none", false],
      ["all", true],
    ]) {
      const { context, warnings, rows } = harness({ keptFor });
      const node = new LoomMemory();
      const { response: memory } = await node.supplyData.call(context({ perItem }), 0);
      await memory.saveContext({ input: "first" }, { output: "x".repeat(5000) });
      assert.ok([...rows.values()].every((row) => row.user_id === keptFor));
      // A resumed history reads the turns back, the long one by key, as the setting serves them.
      const { response: resumed } = await node.supplyData.call(context({ perItem }), 0);
      const history = (await resumed.loadMemoryVariables({})).chat_history.map((m) => m.content.length);
      assert.deepEqual([keptFor, perItem, history], [keptFor, perItem, back ? [5, 5000] : []]);
      // A save is reported only where the history does not read it back.
      assert.deepEqual([keptFor, perItem, warnings.length], [keptFor, perItem, back ? 0 : 2]);
    }
  }
});

test("a conversation whose history read per-item content reads and saves no more of its turns", async () => {
  const { context, calls, warnings, executionLog } = harness({ mirrored: ["memory.list"] });
  const { response: memory } = await new LoomMemory().supplyData.call(context(), 0);
  await memory.loadMemoryVariables({});
  await memory.saveContext({ input: "first" }, { output: "one" });
  assert.equal(calls.filter((call) => call.op === "memory.set").length, 0);
  // The save's human and AI messages are both refused, and the save is reported once.
  assert.deepEqual(warnings, [PROTECTED_MESSAGE]);
  assert.deepEqual(executionLog, [
    ["input", "ai_memory", [[{ json: { action: "saveContext" } }]]],
    ["output", "ai_memory", 0, [[{ json: { action: "saveContext", warning: PROTECTED_MESSAGE } }]]],
  ]);
  // Loading its history again reads nothing, and says why in the load's log.
  const lists = calls.filter((call) => call.op === "memory.list").length;
  assert.deepEqual((await memory.loadMemoryVariables({})).chat_history, []);
  assert.equal(calls.filter((call) => call.op === "memory.list").length, lists);
  assert.deepEqual(warnings.slice(1), [PROTECTED_MESSAGE]);
  const load = [{ json: { action: "loadMemoryVariables", warning: PROTECTED_MESSAGE } }];
  assert.deepEqual(executionLog.slice(-2), [
    ["input", "ai_memory", [[{ json: { action: "loadMemoryVariables" } }]]],
    ["output", "ai_memory", executionLog.length - 2, [load]],
  ]);
  // A later execution of the workflow saves none either; another conversation still saves.
  const { response: later } = await new LoomMemory().supplyData.call(context(), 0);
  await later.saveContext({ input: "second" }, { output: "two" });
  const { response: other } = await new LoomMemory().supplyData.call(context({ sessionId: "other" }), 0);
  await other.saveContext({ input: "first" }, { output: "one" });
  assert.equal(calls.filter((call) => call.op === "memory.set").length, 2);
  assert.ok(
    calls.filter((call) => call.op === "memory.set").every((call) => call.body.session_id !== calls[0].body.session_id),
  );
});

test("a protected conversation idle past the retention is dropped, and one in use stays protected", () => {
  const staticData = {};
  let at = 0;
  const protection = workflowProtection({ getWorkflowStaticData: () => staticData }, () => at);
  protection.protect("a");
  protection.protect("b");
  // A refused turn of "a" records its use, which starts its retention again.
  at = PROTECTION_RETENTION_MS - 1;
  assert.equal(protection.isProtected("a"), true);
  protection.recordUse("a");
  at = PROTECTION_RETENTION_MS;
  assert.deepEqual([protection.isProtected("a"), protection.isProtected("b")], [true, false]);
  // A use of a conversation no longer protected protects it no more.
  protection.recordUse("b");
  assert.equal(protection.isProtected("b"), false);
  at += PROTECTION_REFRESH_MS;
  protection.protect("a");
  assert.deepEqual(staticData.loomProtectedConversations, { a: at });
  at += PROTECTION_RETENTION_MS;
  protection.protect("c");
  assert.deepEqual(staticData.loomProtectedConversations, { c: at });
});

test("a conversation's use is recorded at most once a day, so an execution that only uses it changes no static data", () => {
  const stored = { loomProtectedConversations: { a: 0 } };
  let at = PROTECTION_REFRESH_MS - 1;
  // n8n saves the static data of an execution that set a property on it.
  let changed = false;
  const staticData = new Proxy(stored, {
    set(target, name, value) {
      changed = true;
      return Reflect.set(target, name, value);
    },
  });
  const protection = workflowProtection({ getWorkflowStaticData: () => staticData }, () => at);
  assert.equal(protection.isProtected("a"), true);
  protection.recordUse("a");
  protection.protect("a");
  assert.equal(changed, false);
  // Asking whether it is protected records nothing.
  at = PROTECTION_REFRESH_MS;
  assert.equal(protection.isProtected("a"), true);
  assert.equal(changed, false);
  protection.recordUse("a");
  assert.deepEqual([changed, stored.loomProtectedConversations], [true, { a: at }]);
});

test("an answer of the Loom node that carries per-item content protects the conversation it names", async () => {
  const { context, calls } = harness({ mirrored: ["knowledge.search"] });
  const node = new Loom();
  // Without a Session ID the node names no conversation.
  await node.execute.call(context({ operation: "searchKnowledge", query: "seat", limit: 5, sessionId: "" }));
  const { response: memory } = await new LoomMemory().supplyData.call(context(), 0);
  await memory.saveContext({ input: "first" }, { output: "one" });
  assert.equal(calls.filter((call) => call.op === "memory.set").length, 2);
  await node.execute.call(context({ operation: "searchKnowledge", query: "seat", limit: 5 }));
  const { response: protectedMemory } = await new LoomMemory().supplyData.call(context(), 0);
  await protectedMemory.saveContext({ input: "second" }, { output: "two" });
  assert.equal(calls.filter((call) => call.op === "memory.set").length, 2);
  // The conversation of another user, or of another workflow, with the same Session ID still
  // saves, as does the same user's conversation under another Session ID.
  const { response: bob } = await new LoomMemory().supplyData.call(context({ userId: "bob" }), 0);
  await bob.saveContext({ input: "first" }, { output: "one" });
  const { response: elsewhere } = await new LoomMemory().supplyData.call(
    context({}, { getWorkflow: () => ({ id: "wf2" }) }),
    0,
  );
  await elsewhere.saveContext({ input: "first" }, { output: "one" });
  const { response: other } = await new LoomMemory().supplyData.call(context({ sessionId: "other" }), 0);
  await other.saveContext({ input: "first" }, { output: "one" });
  assert.equal(calls.filter((call) => call.op === "memory.set").length, 8);
});

test("the action node returns Loom search results and binds writes to the user", async () => {
  const { context, calls } = harness();
  const node = new Loom();
  const [remembered] = await node.execute.call(context({ operation: "remember", memoryKey: "seat", value: '"aisle"' }));
  assert.ok(remembered[0].json.memory_id);
  assert.equal(calls[0].body.user_id, "alice");
  assert.equal(calls[0].body.wait_for_verdict, true);
  const [recalled] = await node.execute.call(context({ operation: "recall", query: "seat", limit: 5 }));
  assert.equal(recalled[0].json.entries[0].value, "aisle");
  const [knowledge] = await node.execute.call(context({ operation: "searchKnowledge", query: "seat", limit: 5 }));
  assert.equal(knowledge[0].json.entries[0].title, "Travel");
  for (const call of calls.filter((call) => ["memory.search", "knowledge.search"].includes(call.op))) {
    assert.equal(call.body.namespace_scope, "this");
    assert.equal(call.body.user_id, "alice");
  }
  assert.equal(node.description.usableAsTool, true);
});

test("every request names the nodes' build, the action's and the history's alike", async () => {
  const { version } = require("../package.json");
  const { context, calls } = harness();
  await new Loom().execute.call(context({ operation: "recall", query: "seat", limit: 5 }));
  const { response: memory } = await new LoomMemory().supplyData.call(context(), 0);
  await memory.saveContext({ input: "where to sit" }, { output: "aisle" });
  await memory.loadMemoryVariables({});
  assert.ok(calls.some((c) => c.read === "automatic"));
  assert.deepEqual([...new Set(calls.map((c) => c.build))], [`loom-n8n/${version}`]);
});

test("the remember action declares the workflow's text once its token is refused for reading nothing", async () => {
  const { context, calls } = harness({ refusal: UNDECLARED });
  const [remembered] = await new Loom().execute.call(
    context({ operation: "remember", memoryKey: "seat", value: '"aisle"' }),
  );
  assert.ok(remembered[0].json.memory_id);
  const sets = calls.filter((call) => call.op === "memory.set").map((call) => call.body);
  assert.equal(sets.length, 2);
  assert.ok(sets.every((body) => body.wait_for_verdict === true));
  assert.ok(!("labels" in sets[0]));
  assert.deepEqual(sets[1].labels, []);
});

// A refusal that names the namespaces the token read, or the setting it rests on, is not
// answered by declaring the text from outside Loom.
for (const named of [{ namespaces: ["r1"] }, { setting: "label_person_writes" }]) {
  test(`a refusal naming its ${Object.keys(named)[0]} is not answered by a declaration`, async () => {
    const { context, calls } = harness({ refusal: { ...UNDECLARED, ...named } });
    await assert.rejects(
      new Loom().execute.call(context({ operation: "remember", memoryKey: "seat", value: '"aisle"' })),
      { name: "NodeOperationError" },
    );
    assert.equal(calls.filter((call) => call.op === "memory.set").length, 1);
  });
}

test("a refused chat memory write names the node and the item that supplied the memory", async () => {
  const { context } = harness({ refusal: { ...UNDECLARED, namespaces: ["r1"] } });
  const node = { name: "Trip history", typeVersion: 1 };
  const { response: memory } = await new LoomMemory().supplyData.call(context({}, { getNode: () => node }), 3);
  await assert.rejects(memory.saveContext({ input: "where to sit" }, { output: "aisle" }), (error) => {
    assert.equal(error.name, "NodeOperationError");
    assert.equal(error.node.name, node.name);
    assert.equal(error.context.itemIndex, 3);
    return true;
  });
});

test("user whitespace is normalized before history and action requests", async () => {
  const { context, calls } = harness();
  const memoryNode = new LoomMemory();
  const actionNode = new Loom();
  const message = "x".repeat(5000);
  for (const edge of ["\u0085", "\u001c", "\u001d", "\u001e", "\u001f"]) {
    for (const userId of [`${edge}alice`, `alice${edge}`, `${edge} \t${edge}alice${edge}\t ${edge}`]) {
      const start = calls.length;
      const { response: memory } = await memoryNode.supplyData.call(context({ userId }), 0);
      await memory.saveContext({ input: message }, { output: "saved" });
      const { response: resumed } = await memoryNode.supplyData.call(context({ userId: "alice" }), 0);
      const history = (await resumed.loadMemoryVariables({})).chat_history;
      assert.ok(history.length >= 2, "the canonical user resumes the saved turn");
      assert.equal(history.at(-2).content, message);
      await actionNode.execute.call(context({ userId, operation: "remember", memoryKey: "seat", value: '"aisle"' }));
      await actionNode.execute.call(context({ userId, operation: "recall", query: "seat", limit: 5 }));
      assert.ok(calls.slice(start).some((call) => call.op === "memory.get"));
      for (const call of calls.slice(start)) assert.equal(call.body.user_id, "alice");
    }
  }
});

test("normalized blank users stay shared and normalized sentinel users are refused", async () => {
  const { context, calls } = harness();
  const node = new Loom();
  for (const edge of ["", " ", "\u0085", "\u001c", "\u001d", "\u001e", "\u001f"]) {
    const userId = `${edge}\t ${edge}`;
    await node.execute.call(context({ userId, operation: "recall", query: "seat", limit: 5 }));
    assert.equal(calls.at(-1).body.user_id ?? "-", "-");
    const count = calls.length;
    await assert.rejects(
      node.execute.call(context({ userId: `${edge}-${edge}`, operation: "recall", query: "seat", limit: 5 })),
      /User ID/,
    );
    assert.equal(calls.length, count);
  }
});

test("server refusals fail a node or become an error item when continue-on-fail is selected", async () => {
  const { context } = harness();
  mock.method(globalThis, "fetch", async () => new Response(JSON.stringify({ detail: "forbidden" }), { status: 403 }));
  const node = new Loom();
  const params = { operation: "recall", query: "seat", limit: 5 };
  await assert.rejects(node.execute.call(context(params)), /forbidden|403/);
  const [items] = await node.execute.call(context(params, { continueOnFail: () => true }));
  assert.match(items[0].json.error, /forbidden|403/);
});

test("the bundled tokenizer carries its upstream license text", () => {
  const { readFileSync } = require("node:fs");
  const licenses = readFileSync(require("node:path").join(__dirname, "../dist/THIRD_PARTY_LICENSES.txt"), "utf8");
  const tokenizer = licenses.split("js-tiktoken 1.0.21\n")[1]?.split("\n\n---\n\n")[0];
  assert.match(tokenizer, /Permission is hereby granted/);
});

test("the memory node refuses missing and non-primitive conversation ids", async () => {
  const { context } = harness();
  const node = new LoomMemory();
  for (const sessionId of [undefined, null, {}, [], "", " ", false]) {
    await assert.rejects(node.supplyData.call(context({ sessionId }), 0), /Session ID/);
  }
  for (const sessionId of [0, "valid"]) {
    const supplied = await node.supplyData.call(context({ sessionId }), 0);
    assert.ok(supplied.response);
  }
});
