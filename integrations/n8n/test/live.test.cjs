const assert = require("node:assert/strict");
const { randomUUID } = require("node:crypto");
const { test } = require("node:test");
const { Agent } = require("@clickhouse/loom");
const { HumanMessage, AIMessage } = require("@langchain/core/messages");
const { LoomChatHistory } = require("../dist/nodes/LoomMemory/LoomChatHistory.js");
const { LoomMemory } = require("../dist/nodes/LoomMemory/LoomMemory.node.js");
const { workflowProtection } = require("../dist/nodes/client.js");

test("conversation messages are stored, resumed and cleared in a local Loom deployment", {
  skip: !process.env.LOOM_BASE_URL,
}, async () => {
  const org = `it-n8n-${randomUUID().slice(0, 8)}`;
  const agent = new Agent(org, "default", "n8n", {
    baseUrl: process.env.LOOM_BASE_URL,
    apiKey: process.env.LOOM_API_KEY || undefined,
    logLevel: "off",
  });
  const reader = new Agent(org, "default", "n8n", {
    baseUrl: process.env.LOOM_BASE_URL,
    apiKey: process.env.LOOM_API_KEY || undefined,
    logLevel: "off",
    headers: { "X-Loom-Read": "automatic" },
  });
  const protection = workflowProtection({ getWorkflowStaticData: () => ({}) });
  const node = { name: "Loom", typeVersion: 1 };
  const reads = { reader, node, itemIndex: 0, perItem: "own", warn: (message) => assert.fail(message), protection };
  const history = new LoomChatHistory(agent, "trip", "alice", reads);
  const memoryFor = async (userId) => {
    const context = {
      getCredentials: async () => ({ baseUrl: process.env.LOOM_BASE_URL, apiKey: process.env.LOOM_API_KEY || "" }),
      getNodeParameter: (name) =>
        ({ org, namespace: "default", agent: "n8n", userId, sessionId: "normalized", contextWindowLength: 2 })[name],
      getNode: () => node,
      getWorkflow: () => ({ id: "normalization-check" }),
      getWorkflowStaticData: () => ({}),
    };
    return (await new LoomMemory().supplyData.call(context, 0)).response;
  };
  let memory;
  try {
    await history.addMessage(new HumanMessage("I prefer an aisle seat"));
    await history.addMessage(new AIMessage("x".repeat(5000)));
    const resumed = new LoomChatHistory(agent, "trip", "alice", reads);
    assert.deepEqual(
      (await resumed.getMessages()).map((m) => m.content),
      ["I prefer an aisle seat", "x".repeat(5000)],
    );
    assert.deepEqual(await new LoomChatHistory(agent, "trip", "bob", reads).getMessages(), []);
    await resumed.clear();
    assert.deepEqual(await history.getMessages(), []);
    // Clearing the conversation also prevents a later case from saving the same values.
    for (const [index, edge] of ["\u0085", "\u001c", "\u001d", "\u001e", "\u001f"].entries()) {
      memory = await memoryFor(`${edge}alice${edge}`);
      const input = String(index).repeat(5000);
      const output = `saved ${index}`;
      await memory.saveContext({ input }, { output });
      const canonical = await memoryFor("alice");
      assert.deepEqual(
        (await canonical.loadMemoryVariables({})).chat_history.map((message) => message.content),
        [input, output],
      );
      await memory.clear();
    }
  } finally {
    if (memory) await memory.clear();
    await history.clear();
  }
});
