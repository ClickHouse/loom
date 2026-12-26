/**
 * The reads a client makes on its own: every framework recall callback and knowledge reader
 * of the TypeScript SDK sends through `Agent.automaticRead`, which sends the client's
 * `automaticPerItem` as `include_per_item` and `X-Loom-Read: automatic`, and a knowledge
 * reader whose answer left out per-item documents the caller may read warns once per process.
 */

import { readFileSync } from "node:fs";
import { afterEach, describe, expect, it, vi } from "vitest";
import { Agent } from "./agent.js";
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

// Every recall callback and knowledge reader, by file, with the reads it sends.
const CALLBACKS: Record<string, string[]> = {
  "integrations/langchain.ts": ["knowledge.search", "memory.search"],
  "integrations/google-adk.ts": ["memory.search", "knowledge.search"],
};
const CONTENT_READS = ["memory.search", "memory.list", "memory.get", "knowledge.search", "knowledge.get"];

describe("recall callbacks", () => {
  it.each(Object.entries(CALLBACKS))("%s reads only through automaticRead", (file, ops) => {
    const source = readFileSync(new URL(`./${file}`, import.meta.url), "utf8");
    const automatic = [...source.matchAll(/\.automaticRead\(\s*"([a-z_.]+)"/g)].map((m) => m[1]);
    expect(new Set(automatic)).toEqual(new Set(ops));
    // A typed verb or a plain call of a content read sends no mark.
    expect(source).not.toMatch(/\.recall\(/);
    for (const op of CONTENT_READS) {
      expect(source).not.toMatch(new RegExp(`\\.(call|callRaw|callWithResponse)\\(\\s*"${op.replace(".", "\\.")}"`));
    }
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
