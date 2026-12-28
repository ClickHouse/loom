/**
 * The reads a client makes on its own: every framework recall callback and knowledge reader
 * of the TypeScript SDK sends through `Agent.automaticRead`, which sends the client's
 * `automaticPerItem` as `include_per_item` and `X-Loom-Read: automatic`, and a knowledge
 * reader whose answer left out per-item documents the caller may read warns once per process.
 * Every other read of the integrations is classified in `NOT_AUTOMATIC`, so a new one fails
 * until it is.
 */

import { readdirSync, readFileSync } from "node:fs";
import { afterEach, describe, expect, it, vi } from "vitest";
import { Agent } from "./agent.js";
import { OPS } from "./generated/ops.js";
import { PER_ITEM_WARNING } from "./index.js";
import { LoomMemoryService } from "./integrations/google-adk.js";
import { LoomKnowledgeRetriever, LoomMemoryRetriever } from "./integrations/langchain.js";
import { leftOut, warnLeftOut } from "./per-item.js";
import type { TransportOptions } from "./transport.js";
import { Transport } from "./transport.js";

type Sent = { op: string; body: Record<string, unknown>; read: string | null };

function harness(reply: unknown = { results: [] }, options: Partial<TransportOptions> = {}) {
  const sent: Sent[] = [];
  const fetch = async (url: string, init: RequestInit) => {
    const headers = new Headers(init.headers);
    sent.push({ op: url.split("/v1/")[1], body: JSON.parse(init.body as string), read: headers.get("X-Loom-Read") });
    return new Response(JSON.stringify(reply), { status: 200 });
  };
  const agent = new Agent("acme", "support", "bot", { baseUrl: "http://x", fetch, logLevel: "off", ...options });
  return { agent, sent };
}

// The reads each integration makes on its own, through `automaticRead` (or Mastra's wrapper
// of it, `ownRead`), by file: the recall callbacks and knowledge readers, and the framework
// stores and sessions reading their own scope back.
const AUTOMATIC: Record<string, string[]> = {
  "langchain.ts": ["knowledge.search", "memory.search"],
  "google-adk.ts": ["memory.search", "knowledge.search"],
  "langgraph.ts": ["memory.get", "memory.list", "memory.bulk_get", "memory.search"],
  "mastra-memory.ts": ["memory.get", "memory.list"],
  "openai-agents.ts": ["memory.list", "memory.get"],
  "strands.ts": ["memory.search"],
};
// Every other read of the integrations, by file, with how many places make it: Claude's
// memory tool reads at the model's choice, and `ops.capabilities` answers no content. A read
// anywhere else fails until it goes through `automaticRead` or is listed here.
const NOT_AUTOMATIC: Record<string, Record<string, number>> = {
  "claude-memory.ts": { "knowledge.list": 1, "knowledge.get": 1 },
  "openai-agents.ts": { "ops.capabilities": 1 },
};

const READS = OPS.filter((spec) => spec.readOnly);
const READ_NAMES = new Set<string>(READS.map((spec) => spec.name));
// A group's typed method (`loom.memory.search(...)`) and the Agent's own reads.
const GROUP_READS = new Map<string, string>(READS.map((spec) => [`${spec.group}.${spec.method}`, spec.name]));
const AGENT_READS: Record<string, string> = { recall: "memory.search", ask: "memory.ask", contextPack: "context.pack" };

/** The ops a source reads through `automaticRead` or `ownRead`, and every other read it makes, by op. */
function reads(source: string): { automatic: string[]; other: Record<string, number> } {
  const automatic = [...source.matchAll(/\.(?:automaticRead|ownRead)\(\s*"([a-z_.]+)"/g)].map((m) => m[1]);
  const other: Record<string, number> = {};
  const ops = [
    ...[...source.matchAll(/\.(?:call|callRaw|callWithResponse)\(\s*"([a-z_.]+)"/g)].map((m) => m[1]),
    ...[...source.matchAll(/\.([a-z][A-Za-z]*)\.([a-z][A-Za-z]*)\(/g)].map((m) => GROUP_READS.get(`${m[1]}.${m[2]}`)),
    ...[...source.matchAll(/\.(recall|ask|contextPack)\(/g)].map((m) => AGENT_READS[m[1]]),
  ];
  for (const op of ops) if (op && READ_NAMES.has(op)) other[op] = (other[op] ?? 0) + 1;
  return { automatic, other };
}

const SOURCES = readdirSync(new URL("./integrations/", import.meta.url)).filter(
  (file) => file.endsWith(".ts") && !file.endsWith(".test.ts"),
);

describe("recall callbacks", () => {
  it.each(SOURCES)("%s reads on its own only through automaticRead, and its other reads are listed", (file) => {
    const { automatic, other } = reads(readFileSync(new URL(`./integrations/${file}`, import.meta.url), "utf8"));
    expect(new Set(automatic)).toEqual(new Set(AUTOMATIC[file] ?? []));
    expect(other).toEqual(NOT_AUTOMATIC[file] ?? {});
  });

  it("lists only files that exist", () => {
    expect(SOURCES).toEqual(expect.arrayContaining([...Object.keys(AUTOMATIC), ...Object.keys(NOT_AUTOMATIC)]));
  });

  it("the scan sees a read by name, through a group and through the Agent", () => {
    const source = [
      'await this.agent.automaticRead("memory.search", {});',
      'await this.agent.call(\n  "knowledge.search",\n  {},\n);',
      "await this.client.memory.list({});",
      "await this.agent.recall(query);",
      'await this.agent.call("memory.set", {});',
    ].join("\n");
    expect(reads(source)).toEqual({
      automatic: ["memory.search"],
      other: { "knowledge.search": 1, "memory.list": 1, "memory.search": 1 },
    });
  });

  it("the LangChain knowledge retriever sends the setting and the mark", async () => {
    const { agent, sent } = harness({ results: [] }, { automaticPerItem: true });
    await new LoomKnowledgeRetriever(agent, { k: 2 }).invoke("refunds");
    expect(sent).toEqual([expect.objectContaining({ op: "knowledge.search", read: "automatic" })]);
    expect(sent[0].body).toMatchObject({ query: "refunds", top_k: 2, include_per_item: true });
  });

  it("the LangChain memory retriever reads every agent's rows for its scope", async () => {
    const { agent, sent } = harness();
    await new LoomMemoryRetriever(agent, { scope: { userId: "alice" } }).invoke("seat");
    expect(sent[0]).toMatchObject({ op: "memory.search", read: "automatic" });
    expect(sent[0].body).toMatchObject({ user_id: "alice", agent: "*", include_per_item: "own" });
  });

  it("the ADK service sends both searches as automatic reads", async () => {
    const { agent, sent } = harness();
    await new LoomMemoryService(agent, { appName: "app", topK: 2 }).searchMemory({
      appName: "app",
      userId: "alice",
      query: "travel",
    });
    expect(sent.map((s) => [s.op, s.read, s.body.include_per_item])).toEqual([
      ["memory.search", "automatic", "own"],
      ["knowledge.search", "automatic", "own"],
    ]);
  });
});

describe("Agent.automaticRead", () => {
  it.each([["own"], [false], [true]] as const)("sends %s and the mark; call sends neither", async (setting) => {
    const { agent, sent } = harness({ results: [] }, { automaticPerItem: setting });
    // The client's setting replaces a value the body names.
    await agent.automaticRead("memory.search", { query: "q", include_per_item: setting !== true }, { userId: "alice" });
    await agent.call("memory.search", { query: "q" });
    const [marked, plain] = sent;
    expect(marked.read).toBe("automatic");
    expect(marked.body).toMatchObject({ include_per_item: setting, agent: "*", user_id: "alice", query: "q" });
    expect(plain.read).toBeNull();
    expect(plain.body).not.toHaveProperty("include_per_item");
  });

  it("defaults to own and refuses another setting when the transport is built", () => {
    expect(new Transport({ baseUrl: "http://x", fetch: async () => new Response("{}") }).automaticPerItem).toBe("own");
    for (const bad of ["all", "OWN", 1, null]) {
      expect(
        () =>
          new Transport({
            baseUrl: "http://x",
            fetch: async () => new Response("{}"),
            automaticPerItem: bad as unknown as boolean,
          }),
      ).toThrow(/automaticPerItem must be true, false or "own"/);
    }
  });
});

describe("the left-out warning", () => {
  afterEach(() => vi.restoreAllMocks());

  const applied = (entry: Record<string, unknown>) => ({
    applied: [{ field: "include_per_item", requested: "own", ...entry }],
  });

  it.each([
    [applied({ reason: "left_out", left_out: 3 }), 3],
    [applied({ reason: "left_out", left_out: 0 }), 0],
    // A count that failed, or content a collection limit left out, is not counted.
    [applied({ reason: "left_out", left_out: null }), 0],
    [applied({ reason: "clamped", setting: "recall_per_item", left_out: 4 }), 0],
    [{ applied: [{ field: "top_k", reason: "left_out", left_out: 2 }] }, 0],
    [{}, 0],
  ])("counts only what the request left out (%#)", (answer, count) => {
    expect(leftOut(answer)).toBe(count);
  });

  it("warns once per process for each reader class", () => {
    const emit = vi.spyOn(process, "emitWarning").mockImplementation(() => undefined);
    const log = { debug: vi.fn(), info: vi.fn(), warn: vi.fn(), error: vi.fn() };
    class OnceReader {}
    class OtherReader {}
    warnLeftOut(new OnceReader(), {}, log);
    warnLeftOut(new OnceReader(), applied({ reason: "left_out", left_out: 2 }), log);
    warnLeftOut(new OnceReader(), applied({ reason: "left_out", left_out: 5 }), log);
    warnLeftOut(new OtherReader(), applied({ reason: "left_out", left_out: 1 }), log);
    expect(emit.mock.calls.map((c) => [String(c[0]).split(" left out ")[0], c[1]])).toEqual([
      ["OnceReader", { type: "LoomPerItemWarning" }],
      ["OtherReader", { type: "LoomPerItemWarning" }],
    ]);
    // The package exports that type's name, which a listener of process warnings matches.
    expect(emit.mock.calls.map((c) => c[1])).toEqual([{ type: PER_ITEM_WARNING }, { type: PER_ITEM_WARNING }]);
    expect(String(emit.mock.calls[0][0])).toContain("left out 2 documents you may read");
    expect(String(emit.mock.calls[0][0])).toContain("automaticPerItem: true");
    expect(String(emit.mock.calls[1][0])).toContain("left out 1 document you may read");
    expect(log.warn).not.toHaveBeenCalled();
  });

  it("the LangChain knowledge retriever warns of what its answer left out", async () => {
    const emit = vi.spyOn(process, "emitWarning").mockImplementation(() => undefined);
    const { agent } = harness({
      results: [],
      ...applied({ reason: "left_out", left_out: 6, served: { items: "none", rows: "own" } }),
    });
    await new LoomKnowledgeRetriever(agent).invoke("refunds");
    expect(emit.mock.calls.filter((c) => String(c[0]).startsWith("LoomKnowledgeRetriever left out 6"))).toHaveLength(1);
  });

  it("the ADK service warns of what its document search left out", async () => {
    const emit = vi.spyOn(process, "emitWarning").mockImplementation(() => undefined);
    // Both searches answer with the count; only the document search warns of it.
    const { agent } = harness({
      results: [],
      ...applied({ reason: "left_out", left_out: 2, served: { items: "none", rows: "own" } }),
    });
    await new LoomMemoryService(agent, { appName: "app", topK: 2 }).searchMemory({
      appName: "app",
      userId: "alice",
      query: "travel",
    });
    expect(emit.mock.calls.map((c) => [String(c[0]).split(" you may read")[0], c[1]])).toEqual([
      ["LoomMemoryService left out 2 documents", { type: "LoomPerItemWarning" }],
    ]);
  });
});
