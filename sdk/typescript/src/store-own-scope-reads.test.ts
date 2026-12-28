/**
 * A framework store, session or chat memory reads back its own scope: every read it makes of
 * the rows it keeps (LangGraph's store, the OpenAI Agents session, Mastra's storage, Strands'
 * memory store and `Session`) is one the client makes on its own (`Agent.automaticRead`). It
 * sends the client's `automaticPerItem` as `include_per_item` and `X-Loom-Read: automatic`,
 * and a save the answer kept where the store does not read it back warns with a
 * `LoomKeptWriteWarning`.
 *
 * The scan reads every integration module and `session.ts` whole, their module-level helpers
 * included: only the reads a model or a person chooses (`DELIBERATE`) may read their own
 * scope through a plain `call`, which sends no mark.
 */

import { readdirSync, readFileSync } from "node:fs";
import { afterEach, describe, expect, it, vi } from "vitest";
import { Agent } from "./agent.js";
import { LoomError } from "./errors.js";
import type { WayForward } from "./generated/ops.js";
import { LoomStore } from "./integrations/langgraph.js";
import { LoomMemoryStorage } from "./integrations/mastra-memory.js";
import { LoomSession } from "./integrations/openai-agents.js";
import { LoomMemoryStore } from "./integrations/strands.js";
import {
  type AutomaticPerItem,
  KEPT_WRITE_WARNING,
  type Kept,
  keptElsewhere,
  keptMessage,
  warnKept,
} from "./per-item.js";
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

// Every integration module and the SDK's `Session`.
const SOURCES = [
  ...readdirSync(new URL("./integrations/", import.meta.url))
    .filter((file) => file.endsWith(".ts") && !file.endsWith(".test.ts"))
    .map((file) => `integrations/${file}`),
  "session.ts",
];
// The reads a model or a person chooses, by file: the Claude memory tool's commands.
const DELIBERATE: Record<string, string[]> = {
  "integrations/claude-memory.ts": ["knowledge.list", "knowledge.get"],
};
// Every store, by file, with the ops it reads its own scope with.
const STORES: Record<string, string[]> = {
  "integrations/langgraph.ts": ["memory.get", "memory.list", "memory.bulk_get", "memory.search"],
  "integrations/openai-agents.ts": ["memory.list", "memory.get"],
  "integrations/mastra-memory.ts": ["memory.get", "memory.list"],
  "integrations/strands.ts": ["memory.search"],
  "session.ts": ["context.pack", "conversation.get"],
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

const source = (file: string) => readFileSync(new URL(`./${file}`, import.meta.url), "utf8");

// The ops a source reads its own scope with through a plain call or a typed group read
// (`client.memory.get(...)`), neither of which sends a mark.
const plainReads = (text: string) => [
  ...[...text.matchAll(/\.(?:call|callRaw|callWithResponse)\(\s*"([a-z_.]+)"/g)]
    .map((m) => m[1])
    .filter((op) => OWN_SCOPE_READS.includes(op)),
  ...[...text.matchAll(/\.(memory|knowledge|conversation)\s*\.\s*(get|list|search|bulkGet|keys|threads)\(/g)].map(
    (m) => `${m[1]}.${m[2].replace(/[A-Z]/g, (c) => `_${c.toLowerCase()}`)}`,
  ),
];

describe("the stores' own reads", () => {
  it.each(SOURCES)("%s reads its own scope unmarked only where a model or person chooses the read", (file) => {
    const text = source(file);
    expect(new Set(plainReads(text))).toEqual(new Set(DELIBERATE[file] ?? []));
    expect(text).not.toMatch(/\.recall\(/);
  });

  it("the scan sees the stores and the deliberate reads it allows", () => {
    expect(SOURCES).toEqual(expect.arrayContaining([...Object.keys(STORES), ...Object.keys(DELIBERATE)]));
    expect(
      plainReads(
        'agent.call(\n  "memory.list", {}); agent.call("memory.set", {}); agent.automaticRead("memory.get", {});\n' +
          "agent.client.memory.bulkGet({}); client.conversation\n  .get({}); agent.client.memory.set({})",
      ),
    ).toEqual(["memory.list", "memory.bulk_get", "conversation.get"]);
  });

  it.each(Object.entries(STORES))("%s reads its own scope only through automaticRead", (file, ops) => {
    const text = source(file);
    // `ownRead` is Mastra's wrapper of the mark.
    const automatic = [...text.matchAll(/\.(?:automaticRead|ownRead)\(\s*"([a-z_.]+)"/g)].map((m) => m[1]);
    expect(new Set(automatic)).toEqual(new Set(ops));
    expect(text).toMatch(/warnKept\(this, /);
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

  it("the OpenAI Agents session pops and clears what the setting reads (false)", async () => {
    const key = "openai-agents/00000000000000000001-12345678";
    const { agent, sent } = harness(
      {
        "memory.list": { entries: [{ memory_key: key, value: { role: "user", content: "hi" } }], truncated: false },
        "memory.delete": { tombstoned: true },
      },
      { automaticPerItem: false },
    );
    const session = new LoomSession(agent, "s");
    expect(await session.popItem()).toEqual({ role: "user", content: "hi" });
    await session.clearSession();
    // Each deletes only an item its read, sent with the setting, served.
    expect(marks(sent)).toEqual([
      ["memory.list", "automatic", false],
      ["memory.delete", null, "-"],
      ["memory.list", "automatic", false],
      ["memory.delete", null, "-"],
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
    // It reads the namespace it adds to, whatever the deployment's search default.
    expect(sent[1].body).toMatchObject({ user_id: "alice", bodies: "full", explain: false, namespace_scope: "this" });
  });

  it("a session resumes and reads back its transcript marked and writes it unmarked", async () => {
    const turn = { role: "user" as const, content: "hi" };
    const { agent, sent } = harness({
      "context.pack": { rendered: "plan", sections: {}, section_count: 0, token_budget: 2000 },
      "conversation.get": { found: true, messages: [turn] },
    });
    const session = agent.session("thread-1", { userId: "alice", flushEvery: 1 });
    await session.append(turn);
    const resumed = await session.resume({ query: "plan" });
    expect([resumed.system, resumed.messages]).toEqual(["plan", [turn]]);
    // The pack takes the client's setting: a value handed to it is refused, unsent.
    await expect(session.resume({ pack: { include_per_item: true } as never })).rejects.toThrow(/automaticPerItem/);
    expect(marks(sent)).toEqual([
      ["conversation.create", null, "-"],
      ["conversation.append", null, "-"],
      ["memory.set_from_messages", null, "-"],
      ["context.pack", "automatic", "own"],
      ["conversation.get", "automatic", "own"],
    ]);
    expect(sent[3].body).toMatchObject({ user_id: "alice", session_id: "thread-1" });
    expect(sent[4].body).toMatchObject({ thread_id: "thread-1", user_id: "alice", session_id: "thread-1" });
  });
});

describe("the kept warning", () => {
  afterEach(() => vi.restoreAllMocks());

  const withheld = (namespace = "personal", more: Partial<Kept> = {}, userId = "alice"): Kept => ({
    reason: "derived_from_mirror",
    message: "Kept for you alone.",
    kept_in: { namespace, user_id: userId },
    ...more,
  });

  it.each<[unknown, string | undefined, number]>([
    [{ withheld: withheld() }, undefined, 1],
    // A write of many rows names each row's own.
    [{ written: [{ withheld: withheld() }, {}, { withheld: withheld() }] }, undefined, 2],
    // Kept in the namespace the store reads, it is read back.
    [{ withheld: withheld("support") }, undefined, 0],
    [{ written: [{ withheld: withheld("support") }] }, undefined, 0],
    // A recall that names a user reads back only the rows kept under it; one that names none
    // reads the namespace's under any user.
    [{ withheld: withheld("support", {}, "alice@example.com") }, "alice", 1],
    [{ withheld: withheld("support", {}, "alice@example.com") }, undefined, 0],
    [{ withheld: withheld("support", {}, "alice") }, "alice", 0],
    // An answer without the field, or with another shape, says nothing.
    [{}, "alice", 0],
    [null, undefined, 0],
    [{ withheld: { reason: "x" } }, "alice", 0],
    [{ withheld: "x", written: ["x", { withheld: { kept_in: "x" } }] }, undefined, 0],
  ])("keptElsewhere(%j, %s) names %i rows", (answer, userId, count) => {
    expect(keptElsewhere(answer, "support", "own", userId)).toHaveLength(count);
    expect(keptElsewhere(answer, "support", true, userId)).toHaveLength(count);
  });

  // A kept row carries the items it was drawn from, and no read at `false` serves one, under
  // any user.
  it.each<[unknown, number]>([
    [{ withheld: withheld() }, 1],
    [{ withheld: withheld("support", {}, "alice") }, 1],
    [{ written: [{ withheld: withheld("support") }, {}, { withheld: withheld() }] }, 2],
    [{}, 0],
    [{ withheld: { reason: "x" } }, 0],
  ])("at false keptElsewhere(%j) names every kept row, %i", (answer, count) => {
    expect(keptElsewhere(answer, "support", false, "alice")).toHaveLength(count);
    expect(keptElsewhere(answer, "support", false)).toHaveLength(count);
  });

  it("the message names the rows, where they are kept and the ways forward", () => {
    const label: WayForward = { route: "label_person_writes", change: "label the person's writes" };
    const kept = [
      withheld("personal", { ways_forward: [label, { route: "publish_in_dashboard", link: "https://example.com/p" }] }),
      withheld("personal", { ways_forward: [label] }),
    ];
    expect(keptMessage("LoomStore", kept)).toBe(
      "LoomStore: 2 saved rows were kept in namespace 'personal' under user 'alice', a scope it does not read " +
        "back; ways forward: label_person_writes (label the person's writes), " +
        "publish_in_dashboard (https://example.com/p)",
    );
    expect(keptMessage("LoomStore", [withheld()])).toBe(
      "LoomStore: 1 saved row was kept in namespace 'personal' under user 'alice', a scope it does not read back",
    );
    // Rows kept in different places name each place once.
    expect(keptMessage("LoomStore", [withheld(), withheld("personal", {}, "bob"), withheld()])).toBe(
      "LoomStore: 3 saved rows were kept in namespace 'personal' under user 'alice' and namespace 'personal' " +
        "under user 'bob', scopes it does not read back",
    );
    expect(() => keptMessage("LoomStore", [])).toThrow(LoomError);
  });

  // The stores that warn when each save answers `withheld`, on a client at `setting`, the
  // session scoped to `userId`.
  async function warners(kept: Kept, setting: AutomaticPerItem, userId?: string): Promise<string[]> {
    const emit = vi.spyOn(process, "emitWarning").mockImplementation(() => {});
    const one = { version: 1, status: "active", withheld: kept };
    const { agent } = harness(
      {
        "memory.get": { found: false },
        "memory.set": one,
        "memory.set_from_messages": { written: [{ memory_key: "k", withheld: kept }] },
      },
      { automaticPerItem: setting },
    );
    await new LoomStore(agent).put(["u"], "k", { seat: "aisle" });
    await new LoomMemoryStore(agent).add("Alice prefers aisle seats");
    const now = new Date("2026-09-16T10:00:00Z");
    const thread = { id: "t1", resourceId: "alice", title: "t", createdAt: now, updatedAt: now, metadata: {} };
    await new LoomMemoryStorage(agent, { resourceId: "alice" }).saveThread({ thread });
    await agent.session("thread-1", { flushEvery: 1, userId }).append({ role: "user", content: "hi" });
    const warned = emit.mock.calls.filter(([, options]) => (options as { type?: string })?.type === KEPT_WRITE_WARNING);
    emit.mockRestore();
    return warned.map(([message]) => String(message).split(":")[0]);
  }

  it("at false each store's save warns of every row kept, wherever it is kept", async () => {
    const all = ["LoomStore", "LoomMemoryStore", "LoomMemoryStorage", "Session"];
    // A kept row carries the items it was drawn from, and no read at `false` serves one,
    // whatever namespace and user it is kept under and the store reads.
    for (const kept of [withheld(), withheld("support"), withheld("support", {}, "-")]) {
      expect(await warners(kept, false)).toEqual(all);
      expect(await warners(kept, false, kept.kept_in.user_id)).toEqual(all);
    }
  });

  it.each<AutomaticPerItem>(["own", true])(
    "at %s each store's save warns when it was kept where the store does not read it",
    async (setting) => {
      expect(await warners(withheld(), setting)).toEqual([
        "LoomStore",
        "LoomMemoryStore",
        "LoomMemoryStorage",
        "Session",
      ]);
      // Kept in the namespace: the LangGraph store's reads, made on the client's own, serve
      // the token's own kept rows whatever user they name, and a search and a session that
      // name no user read every user's; the Mastra storage reads only its resource's user.
      expect(await warners(withheld("support"), setting)).toEqual([]);
      const person = withheld("support", {}, "alice@example.com");
      expect(await warners(person, setting)).toEqual(["LoomMemoryStorage"]);
      expect(await warners(withheld("support", {}, "-"), setting)).toEqual(["LoomMemoryStorage"]);
      // A session that names a user: `resume()`'s pack reads its flush's memories under that
      // user alone. "-" names none.
      expect(await warners(person, setting, "alice")).toEqual(["LoomMemoryStorage", "Session"]);
      expect(await warners(withheld("support"), setting, "alice")).toEqual([]);
      expect(await warners(person, setting, "-")).toEqual(["LoomMemoryStorage"]);
    },
  );

  it.each<[AutomaticPerItem, string | undefined, string, number]>([
    // At `false` its reads serve no kept row, under any user.
    [false, "alice", "alice@example.com", 1],
    [false, "alice", "alice", 1],
    [false, undefined, "alice", 1],
    [false, undefined, "-", 1],
    // At `"own"` and `true` they serve the token's own kept rows whatever user they name.
    ["own", "alice", "alice@example.com", 0],
    ["own", undefined, "alice", 0],
    [true, "alice", "alice@example.com", 0],
    [true, undefined, "alice", 0],
  ])(
    "an OpenAI Agents session at %s under %s warns of an addition kept under %s %i times",
    async (setting, userId, keptUser, count) => {
      const emit = vi.spyOn(process, "emitWarning").mockImplementation(() => {});
      const { agent } = harness(
        {
          "ops.capabilities": { ops: [{ name: "memory.append_batch" }] },
          "memory.append_batch": { written: [{ memory_key: "k", withheld: withheld("support", {}, keptUser) }] },
        },
        { automaticPerItem: setting },
      );
      await new LoomSession(agent, "s", { userId }).addItems([{ role: "user", content: "hi" }]);
      const warned = emit.mock.calls.filter(
        ([, options]) => (options as { type?: string })?.type === KEPT_WRITE_WARNING,
      );
      emit.mockRestore();
      expect(warned).toHaveLength(count);
    },
  );

  it.each<[string, string, number]>([
    ["alice", "alice@example.com", 1],
    ["alice", "alice", 0],
    // Under `-` it searches every user's rows, so it reads back a row kept under any.
    ["-", "alice@example.com", 0],
  ])("a Strands store scoped to %s warns of an add kept under %s %i times", async (userId, keptUser, count) => {
    const emit = vi.spyOn(process, "emitWarning").mockImplementation(() => {});
    const { agent } = harness({ "memory.set": { version: 1, withheld: withheld("support", {}, keptUser) } });
    // It searches under its scope's user, so a row kept under another one is not read back.
    await new LoomMemoryStore(agent, { scope: { userId } }).add("Alice prefers aisle seats");
    const warned = emit.mock.calls.filter(([, options]) => (options as { type?: string })?.type === KEPT_WRITE_WARNING);
    expect(warned).toHaveLength(count);
  });

  it("a session's flush whose warning throws is not sent again", async () => {
    vi.spyOn(process, "emitWarning").mockImplementation(() => {
      throw new Error("warned");
    });
    const { agent, sent } = harness({
      "memory.set_from_messages": { written: [{ memory_key: "k", withheld: withheld() }] },
    });
    const session = agent.session("thread-1", { flushEvery: 1 });
    await expect(session.append({ role: "user", content: "hi" })).rejects.toThrow("warned");
    // The batch was taken before the warning: nothing is left to send again.
    expect(session.buffered).toEqual([]);
    expect(await session.flush()).toBeUndefined();
    expect(sent.filter((s) => s.op === "memory.set_from_messages")).toHaveLength(1);
  });

  it("without a process warning it logs one line", () => {
    const log = { warn: vi.fn() };
    const proc = globalThis.process;
    vi.stubGlobal("process", undefined);
    try {
      warnKept(new LoomStore(harness({}).agent), { withheld: withheld() }, "support", "own", log as never);
    } finally {
      vi.stubGlobal("process", proc);
    }
    expect(log.warn).toHaveBeenCalledWith(expect.stringMatching(/^LoomStore: 1 saved row was kept/));
  });
});
