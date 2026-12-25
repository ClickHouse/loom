/**
 * A framework store, session or chat memory reads back its own scope: every read it makes of
 * the rows it keeps (LangGraph's store, the OpenAI Agents session, Mastra's storage, Strands'
 * memory store and `Session`) is one the client makes on its own (`Agent.automaticRead`). It
 * sends the client's `automaticPerItem` as `include_per_item` and `X-Loom-Read: automatic`,
 * so the store reads back the rows its token kept or labelled, and a save the answer kept
 * outside the store's namespace warns with a `LoomKeptWriteWarning`.
 */

import { readFileSync } from "node:fs";
import { afterEach, describe, expect, it, vi } from "vitest";
import { Agent } from "./agent.js";
import { LoomStore } from "./integrations/langgraph.js";
import { LoomMemoryStorage } from "./integrations/mastra-memory.js";
import { LoomSession } from "./integrations/openai-agents.js";
import { LoomMemoryStore } from "./integrations/strands.js";
import { type AutomaticPerItem, KEPT_WRITE_WARNING, keptElsewhere, keptMessage, warnKept } from "./per-item.js";
import type { TransportOptions } from "./transport.js";

type Sent = { op: string; body: Record<string, unknown>; read: string | null };
type Reply = unknown | ((body: Record<string, unknown>) => unknown);

function harness(replies: Record<string, Reply>, options: Partial<TransportOptions> = {}) {
  const sent: Sent[] = [];
  const fetch = async (url: string, init: RequestInit) => {
    const op = url.split("/v1/")[1];
    const body = JSON.parse(init.body as string) as Record<string, unknown>;
    sent.push({ op, body, read: new Headers(init.headers).get("X-Loom-Read") });
    const reply = replies[op] ?? {};
    return new Response(JSON.stringify(typeof reply === "function" ? reply(body) : reply), { status: 200 });
  };
  const agent = new Agent("acme", "support", "bot", { baseUrl: "http://x", fetch, logLevel: "off", ...options });
  return { agent, sent };
}

// Each request's op, its read mark and the include_per_item it sent ("-" for none).
const marks = (sent: Sent[]) => sent.map((s) => [s.op, s.read, s.body.include_per_item ?? "-"]);

// Every store, by file, with the ops it reads its own scope with.
const STORES: Record<string, string[]> = {
  "integrations/langgraph.ts": ["memory.get", "memory.list", "memory.bulk_get", "memory.search"],
  "integrations/openai-agents.ts": ["memory.list", "memory.get"],
  "integrations/mastra-memory.ts": ["memory.get", "memory.list"],
  "integrations/strands.ts": ["memory.search"],
  "session.ts": ["conversation.get"],
};
const OWN_SCOPE_READS = [
  "memory.get",
  "memory.list",
  "memory.search",
  "memory.bulk_get",
  "memory.keys",
  "conversation.get",
  "conversation.threads",
  "knowledge.get",
  "knowledge.list",
  "knowledge.search",
];

describe("the stores' own reads", () => {
  it.each(Object.entries(STORES))("%s reads its own scope only through automaticRead", (file, ops) => {
    const source = readFileSync(new URL(`./${file}`, import.meta.url), "utf8");
    // `ownRead` and `read` are the files' wrappers of the mark.
    const automatic = [...source.matchAll(/\.(?:automaticRead|ownRead|read)\(\s*"([a-z_.]+)"/g)].map((m) => m[1]);
    expect(new Set(automatic)).toEqual(new Set(ops));
    expect(source).not.toMatch(/\.recall\(/);
    for (const op of OWN_SCOPE_READS) {
      expect(source).not.toMatch(new RegExp(`\\.(call|callRaw|callWithResponse)\\(\\s*"${op.replace(".", "\\.")}"`));
    }
    expect(source).toMatch(/warnKept\(this, /);
  });

  const row = { found: true, memory_key: "lg/u/k", value: { seat: "aisle" }, created_at: "2026-09-16T10:00:00Z" };

  it.each<AutomaticPerItem>(["own", false, true])(
    "the LangGraph store reads every row marked (%s)",
    async (setting) => {
      const { agent, sent } = harness(
        {
          "memory.get": row,
          "memory.list": { entries: [{ memory_key: "lg/u/k" }], truncated: false },
          "memory.bulk_get": { results: { "lg/u/k": row } },
          "memory.search": { results: [{ memory_key: "lg/u/k", similarity: 0.9 }] },
          "memory.set": { version: 1 },
        },
        { automaticPerItem: setting },
      );
      const store = new LoomStore(agent);
      await store.put(["u"], "k", { seat: "aisle" });
      expect((await store.get(["u"], "k"))?.value).toEqual({ seat: "aisle" });
      expect((await store.search(["u"])).map((i) => i.key)).toEqual(["k"]);
      expect((await store.search(["u"], { query: "seat" })).map((i) => i.score)).toEqual([0.9]);
      expect(await store.listNamespaces()).toEqual([["u"]]);
      expect(marks(sent)).toEqual([
        ["memory.set", null, "-"],
        ["memory.get", "automatic", setting],
        ["memory.list", "automatic", setting],
        ["memory.bulk_get", "automatic", setting],
        ["memory.search", "automatic", setting],
        ["memory.bulk_get", "automatic", setting],
        ["memory.list", "automatic", setting],
      ]);
      // It ranks the rows bulk_get reads: the bound agent's, in this namespace.
      expect(sent[4].body).toMatchObject({ agent: "bot", namespace_scope: "this" });
    },
  );

  it("the OpenAI Agents session reads its items marked and adds them unmarked", async () => {
    const key = "openai-agents/00000000000000000001-12345678";
    const { agent, sent } = harness({
      "ops.capabilities": { ops: [{ name: "memory.append_batch" }] },
      "memory.append_batch": { written: [] },
      "memory.list": { entries: [{ memory_key: key, value: null, value_truncated: true }], truncated: false },
      "memory.get": { found: true, value: { role: "user", content: "whole" } },
    });
    const session = new LoomSession(agent, "s", { userId: "alice" });
    await session.addItems([{ role: "user", content: "hi" }]);
    expect(await session.getItems()).toEqual([{ role: "user", content: "whole" }]);
    expect(marks(sent)).toEqual([
      ["ops.capabilities", null, "-"],
      ["memory.append_batch", null, "-"],
      ["memory.list", "automatic", "own"],
      ["memory.get", "automatic", "own"],
    ]);
  });

  it("the Mastra storage reads its rows marked and writes them unmarked", async () => {
    const { agent, sent } = harness({ "memory.get": { found: false }, "memory.set": { version: 1, status: "active" } });
    const storage = new LoomMemoryStorage(agent, { resourceId: "alice" });
    const now = new Date("2026-09-16T10:00:00Z");
    const thread = { id: "t1", resourceId: "alice", title: "t", createdAt: now, updatedAt: now, metadata: {} };
    await storage.saveThread({ thread });
    expect(await storage.getThreadById({ threadId: "t1" })).toBeNull();
    expect(marks(sent)).toEqual([
      ["memory.set", null, "-"],
      ["memory.get", "automatic", "own"],
    ]);
    expect(sent[1].body).toMatchObject({ user_id: "alice", agent: "bot" });
  });

  it("the Strands store searches marked and adds unmarked", async () => {
    const hit = { memory_key: "strands/k", memory_type: "semantic", content_excerpt: "aisle", similarity: 0.9 };
    const { agent, sent } = harness({ "memory.search": { results: [hit] } }, { automaticPerItem: false });
    const store = new LoomMemoryStore(agent, { scope: { userId: "alice" } });
    await store.add("Alice prefers aisle seats");
    expect((await store.search("seat")).map((e) => e.content)).toEqual(["aisle"]);
    expect(marks(sent)).toEqual([
      ["memory.set", null, "-"],
      ["memory.search", "automatic", false],
    ]);
    expect(sent[1].body).toMatchObject({ user_id: "alice", bodies: "full", explain: false });
  });

  it("a session reads back its transcript marked and writes it unmarked", async () => {
    const turn = { role: "user" as const, content: "hi" };
    const { agent, sent } = harness({ "conversation.get": { found: true, messages: [turn] } });
    const session = agent.session("thread-1", { userId: "alice", flushEvery: 1 });
    await session.append(turn);
    expect(await session.history()).toEqual([turn]);
    expect(marks(sent)).toEqual([
      ["conversation.create", null, "-"],
      ["conversation.append", null, "-"],
      ["memory.set_from_messages", null, "-"],
      ["conversation.get", "automatic", "own"],
    ]);
    expect(sent[3].body).toMatchObject({ thread_id: "thread-1", user_id: "alice", session_id: "thread-1" });
  });
});

describe("the kept warning", () => {
  afterEach(() => vi.restoreAllMocks());

  const withheld = (namespace = "personal", more: Record<string, unknown> = {}) => ({
    kept_in: { namespace, user_id: "alice" },
    ...more,
  });

  it.each([
    [{ withheld: withheld() }, 1],
    // A write of many rows names each row's own.
    [{ written: [{ withheld: withheld() }, {}, { withheld: withheld() }] }, 2],
    // Kept in the namespace the store reads, it is read back.
    [{ withheld: withheld("support") }, 0],
    [{ written: [{ withheld: withheld("support") }] }, 0],
    // An answer without the field, or with another shape, says nothing.
    [{}, 0],
    [null, 0],
    [{ withheld: { reason: "x" } }, 0],
    [{ withheld: "x", written: ["x", { withheld: { kept_in: "x" } }] }, 0],
  ])("keptElsewhere(%j) names %i rows", (answer, count) => {
    expect(keptElsewhere(answer, "support")).toHaveLength(count);
  });

  it("the message names the rows, where they are kept and the ways forward", () => {
    const label = { route: "label_person_writes", change: "label the person's writes" };
    const kept = [
      withheld("personal", { ways_forward: [label, { route: "publish_in_dashboard", link: "https://example.com/p" }] }),
      withheld("personal", { ways_forward: [label] }),
    ];
    expect(keptMessage("LoomStore", kept, "support")).toBe(
      "LoomStore: 2 saved rows were kept in namespace 'personal' under user 'alice', outside 'support', " +
        "where it does not read them back; ways forward: label_person_writes (label the person's writes), " +
        "publish_in_dashboard (https://example.com/p)",
    );
    expect(keptMessage("LoomStore", [withheld()], "support")).toBe(
      "LoomStore: 1 saved row was kept in namespace 'personal' under user 'alice', outside 'support', " +
        "where it does not read them back",
    );
  });

  it("each store's save warns when it was kept outside the namespace", async () => {
    const emit = vi.spyOn(process, "emitWarning").mockImplementation(() => {});
    const one = { version: 1, status: "active", withheld: withheld() };
    const { agent } = harness({
      "memory.get": { found: false },
      "memory.set": one,
      "conversation.append": one,
      "memory.set_from_messages": { written: [{ memory_key: "k", withheld: withheld() }] },
    });
    await new LoomStore(agent).put(["u"], "k", { seat: "aisle" });
    await new LoomMemoryStore(agent).add("Alice prefers aisle seats");
    const now = new Date("2026-09-16T10:00:00Z");
    const thread = { id: "t1", resourceId: "alice", title: "t", createdAt: now, updatedAt: now, metadata: {} };
    await new LoomMemoryStorage(agent, { resourceId: "alice" }).saveThread({ thread });
    await agent.session("thread-1", { flushEvery: 1 }).append({ role: "user", content: "hi" });
    const warned = emit.mock.calls.filter(([, options]) => (options as { type?: string })?.type === KEPT_WRITE_WARNING);
    expect(warned.map(([message]) => String(message).split(":")[0])).toEqual([
      "LoomStore",
      "LoomMemoryStore",
      "LoomMemoryStorage",
      "Session",
      "Session",
    ]);
    expect(String(warned[0][0])).toContain(": 1 saved row was kept in namespace 'personal' under user 'alice'");
  });

  it("without a process warning it logs one line", () => {
    const log = { warn: vi.fn() };
    const proc = globalThis.process;
    vi.stubGlobal("process", undefined);
    try {
      warnKept(new LoomStore(harness({}).agent), { withheld: withheld() }, "support", log as never);
    } finally {
      vi.stubGlobal("process", proc);
    }
    expect(log.warn).toHaveBeenCalledWith(expect.stringMatching(/^LoomStore: 1 saved row was kept/));
  });
});
