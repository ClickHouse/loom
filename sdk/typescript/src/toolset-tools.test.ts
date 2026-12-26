/**
 * `agent.tools(scope, { toolset })` is a minimal MCP client of the server (the twin of the
 * Python SDK's tests): one session whose `initialize` must echo the toolset and the reply
 * ceiling asked for, one paged listing kept as the server sent it, and `tools/call`
 * labelled as an HTTP call of the same op is, returning the result text whole. A refusal
 * throws its typed error with `raiseErrors`; an answer that did not apply a sent field
 * throws in every mode. The client's audience goes into a call's arguments, never into a
 * header MCP refuses, and a client with one is refused a call of an op this SDK does not
 * know. Only a 404, the MCP transport's answer for a session the server no
 * longer knows, opens the session again and resends, a load that fails ends the session it
 * opened, and a failure to end the session is logged, never thrown. An option sent as a
 * header that a header cannot carry is refused by its name.
 */
import { createHash } from "node:crypto";
import { readFileSync } from "node:fs";
import { describe, expect, it, vi } from "vitest";
import { FakeMcp, LISTING, toolResult } from "../test/fake-mcp.js";
import { Agent } from "./agent.js";
import { canonicalJson } from "./canonical-json.js";
import {
  BackendUnavailable,
  DelegationRequired,
  LoomError,
  NotAppliedError,
  RateLimited,
  TimeoutError,
  ValidationError,
} from "./errors.js";
import { keepingNumbers, mcpAgent, PROTOCOL_VERSION } from "./mcp-client.js";
import { AgentTools, frameworkTools } from "./tools.js";
import { ToolsetTools } from "./toolset-tools.js";

function args(call: { body: Record<string, unknown> | undefined }): Record<string, unknown> {
  const params = call.body?.params as { arguments?: Record<string, unknown> } | undefined;
  return params?.arguments ?? {};
}

async function refused(p: Promise<unknown>): Promise<unknown> {
  try {
    await p;
  } catch (e) {
    return e;
  }
  throw new Error("expected a refusal");
}

describe("ToolsetTools compactPaths", () => {
  const search = { query: "parsers", bodies: "paths" };
  const answer = {
    results: [{ path: "src/z@1/a+b.ts" }, { path: "a/$name_2.py" }],
    retrieval_risk: "low",
    retrieval_confidence: 0.8,
    as_of: { commit: "abcdef0" },
    trace_run_id: "0123456789abcdef".repeat(2),
  };
  const text = JSON.stringify(answer, null, 2);
  function endpoint(result = toolResult(answer, text)) {
    return new FakeMcp({
      tools: [...LISTING, { name: "loom_code_search", description: "Search code.", inputSchema: {} }],
      onCall: () => result,
    });
  }

  it("saves the original receipt only for the opted-in call and preserves rank", async () => {
    const fake = endpoint();
    const tools = fake.agent().tools({}, { toolset: "context" });
    const compactPaths = vi.fn();
    const result = await tools.execute("loom_code_search", search, { compactPaths, toolCallId: "t1" });
    expect(result).toBe("src/z@1/a+b.ts\na/$name_2.py");
    expect(compactPaths).toHaveBeenCalledExactlyOnceWith(text);
    expect(args(fake.calls()[0])).toEqual(search);
    expect(fake.calls()[0].headers.get("x-loom-tool-call-id")).toBe("t1");
    expect(await tools.execute("loom_code_search", search)).toBe(text);
    expect(compactPaths).toHaveBeenCalledTimes(1);
  });

  it("accepts reordered members and keeps the original receipt", async () => {
    const reversed = JSON.stringify(Object.fromEntries(Object.entries(answer).reverse()));
    const tools = endpoint(toolResult(answer, reversed)).agent().tools({}, { toolset: "context" });
    const compactPaths = vi.fn();
    expect(await tools.execute("loom_code_search", search, { compactPaths })).toBe("src/z@1/a+b.ts\na/$name_2.py");
    expect(compactPaths).toHaveBeenCalledExactlyOnceWith(reversed);
  });

  it.each(['{"retrieval_risk":"high",' + text.slice(1), text.replace('"path":', '"path":"conflict","path":')])(
    "does not shorten conflicting members (%#)",
    async (ambiguous) => {
      const tools = endpoint(toolResult(answer, ambiguous)).agent().tools({}, { toolset: "context" });
      const compactPaths = vi.fn();
      expect(await tools.execute("loom_code_search", search, { compactPaths })).toBe(ambiguous);
      expect(compactPaths).not.toHaveBeenCalled();
    },
  );

  it("keeps the follow-up after the paths through loom_op and awaits receipt storage", async () => {
    const note = "More hits with bodies=auto.";
    const paths = ["x", "y", "z", ".gitignore", "a".repeat(1024)];
    const full = {
      ...answer,
      results: paths.map((path) => ({ path })),
      retrieval_confidence: 1,
      as_of: { commit: "a".repeat(64) },
      note,
    };
    const receipt = JSON.stringify(full);
    const tools = endpoint(toolResult(full, receipt)).agent().tools({}, { toolset: "context" });
    const call = { op: "code.search", arguments: { ...search, explain: false } };
    const compactPaths = vi.fn(async () => {});
    expect(await tools.execute("loom_op", call, { compactPaths })).toBe([...paths, note].join("\n"));
    expect(compactPaths).toHaveBeenCalledExactlyOnceWith(receipt);
    const failure = new Error("receipt storage failed");
    await expect(
      tools.execute("loom_op", call, {
        compactPaths: async () => {
          throw failure;
        },
      }),
    ).rejects.toBe(failure);
  });

  it("preserves other calls and checks the applied audience before handing off a receipt", async () => {
    const fake = endpoint();
    const tools = fake.agent().tools({}, { toolset: "context" });
    const compactPaths = vi.fn();
    for (const input of [{ query: "a" }, { ...search, bodies: "auto" }, { ...search, explain: true }])
      expect(await tools.execute("loom_code_search", input, { compactPaths })).toBe(text);
    expect(await tools.execute("loom_search", search, { compactPaths })).toBe(text);
    const scoped = fake.agent("support", "group:support").tools({}, { toolset: "context" });
    await expect(scoped.execute("loom_code_search", search, { compactPaths })).rejects.toThrow(NotAppliedError);
    expect(compactPaths).not.toHaveBeenCalled();
  });

  it.each([
    { retrieval_risk: "high" },
    { retrieval_confidence: -0.1 },
    { retrieval_confidence: 1.1 },
    { retrieval_confidence: "0.5" },
    { retrieval_confidence: null },
    { as_of: { commit: "deadbe" } },
    { as_of: { commit: "A".repeat(40) } },
    { as_of: { commit: "a".repeat(65) } },
    { as_of: { ...answer.as_of, stale: true } },
    { trace_run_id: undefined },
    { trace_run_id: "0".repeat(31) },
    { trace_run_id: "F".repeat(32) },
    { note: "More hits" },
    { note: null },
    { partial: true },
    { results: [] },
    { results: [null] },
    { results: [{ path: "a", line: 5 }] },
    { results: [{ path: "a" }, { path: "a" }] },
    { results: Array.from("abcdef", (path) => ({ path })) },
    ...[
      "",
      1,
      ".",
      "..",
      "a/./b",
      "a/../b",
      "/a",
      "a/",
      "a//b",
      "-a",
      "a b",
      "x\n",
      "x\u0000",
      "x\u202e",
      "x\\y",
      "a".repeat(1025),
    ].map((path) => ({ results: [{ path }] })),
  ])("keeps the full reply for an ineligible answer (%#)", async (change) => {
    const body = { ...answer, ...change };
    const original = JSON.stringify(body);
    const tools = endpoint(toolResult(body, original)).agent().tools({}, { toolset: "context" });
    const compactPaths = vi.fn();
    expect(await tools.execute("loom_code_search", search, { compactPaths })).toBe(original);
    expect(compactPaths).not.toHaveBeenCalled();
  });

  it("keeps refusals, metadata, multiple blocks, missing or mismatched answers and cut text", async () => {
    const block = { type: "text", text };
    const reply = toolResult(answer, text);
    const compactPaths = vi.fn();
    for (const result of [
      toolResult(answer, text, true),
      toolResult(undefined, text),
      toolResult({ ...answer, retrieval_confidence: 0 }, text),
      { ...reply, _meta: {} },
      { ...reply, content: [{ ...block, annotations: {} }] },
      { ...reply, content: [block, { type: "image" }] },
    ]) {
      const tools = endpoint(result).agent().tools({}, { toolset: "context" });
      expect(await tools.execute("loom_code_search", search, { compactPaths })).toBe(text);
    }
    const cut = text.slice(0, -1);
    const tools = endpoint(toolResult(answer, cut)).agent().tools({}, { toolset: "context" });
    expect(await tools.execute("loom_code_search", search, { compactPaths })).toBe(cut);
    expect(compactPaths).not.toHaveBeenCalled();
  });
});

describe("ToolsetTools", () => {
  it("serves every call from one session and one paged listing", async () => {
    const fake = new FakeMcp({ pages: 2 });
    const tools = fake.agent().tools({}, { toolset: "context" });
    await Promise.all(Array.from({ length: 10 }, (_, i) => tools.execute("loom_search", { query: `q${i}` })));
    const methods = fake.methods();
    expect(methods.filter((m) => m === "initialize")).toHaveLength(1);
    expect(methods.filter((m) => m === "notifications/initialized")).toHaveLength(1);
    expect(methods.filter((m) => m === "tools/list")).toHaveLength(2);
    expect(methods.filter((m) => m === "tools/call")).toHaveLength(10);
    const first = fake.requests[0];
    expect(first.url.searchParams.get("toolset")).toBe("context");
    expect(first.url.searchParams.has("reply_chars")).toBe(false);
    expect(first.headers.get("MCP-Protocol-Version")).toBe(PROTOCOL_VERSION);
    expect(first.headers.get("Accept")).toBe("application/json, text/event-stream");
    expect(first.body?.params).toMatchObject({ clientInfo: { name: "bot" } });
    expect(fake.calls().every((c) => c.headers.get("Mcp-Session-Id") === "s1")).toBe(true);
    await tools.close();
    expect(fake.methods().at(-1)).toBe("DELETE");
    expect(fake.requests.at(-1)?.headers.get("Mcp-Session-Id")).toBe("s1");
  });

  it("keeps the listing unchanged in every shape", async () => {
    const tools = await new FakeMcp().agent().tools({}, { toolset: "context" }).load();
    const names = LISTING.map((t) => t.name);
    expect(tools.definitions().map((d) => d.name)).toEqual(names);
    expect(tools.definitions().map((d) => d.parameters)).toEqual(LISTING.map((t) => t.inputSchema));
    const anthropic = tools.definitions("anthropic");
    expect(anthropic.map((d) => d.description)).toEqual(LISTING.map((t) => t.description));
    expect(anthropic.map((d) => d.input_schema)).toEqual(LISTING.map((t) => t.inputSchema));
    expect(tools.definitions("openai").map((d) => d.function.parameters)).toEqual(LISTING.map((t) => t.inputSchema));
    expect(tools.has("loom_fetch")).toBe(true);
    expect(tools.has("loom_recall")).toBe(false);
  });

  it("opens the session again after a 404 and resends once", async () => {
    const fake = new FakeMcp({
      onCall: (_p, n) => (n === 1 ? new Response("{}", { status: 404 }) : toolResult({ found: true }, "ok")),
    });
    const tools = await fake.agent().tools({}, { toolset: "context" }).load();
    expect(await tools.execute("loom_fetch", { source_uri: "docs/a.md" })).toBe("ok");
    expect(fake.methods().filter((m) => m === "initialize")).toHaveLength(2);
    expect(fake.calls()).toHaveLength(2);
    expect(fake.calls()[1].headers.get("Mcp-Session-Id")).toBe("s2");
  });

  it.each([404, 500])("resends no other failure (%i)", async (status) => {
    const fake = new FakeMcp({ onCall: () => new Response("{}", { status }) });
    const tools = await fake.agent().tools({}, { toolset: "context" }).load();
    expect(await refused(tools.execute("loom_fetch", { source_uri: "docs/a.md" }))).toBeInstanceOf(LoomError);
    // A 404 opens the session once more and resends once; a 500 is never resent.
    expect(fake.calls()).toHaveLength(status === 404 ? 2 : 1);
  });

  it("refuses a protocol version it does not speak", async () => {
    const tools = new FakeMcp({ version: "2024-11-05" }).agent().tools({}, { toolset: "context" });
    await expect(tools.load()).rejects.toThrow("server speaks MCP 2024-11-05; this SDK speaks");
  });

  it.each([
    ["an older server", null],
    ["another toolset", { loom: { toolset: "core", reply_chars: null } }],
  ])("throws NotAppliedError for a toolset the server did not apply (%s)", async (_name, meta) => {
    const fake = new FakeMcp({ meta });
    const err = await refused(fake.agent().tools({}, { toolset: "Context" }).load());
    expect(err).toBeInstanceOf(NotAppliedError);
    expect((err as NotAppliedError).fields).toEqual(["toolset"]);
    expect((err as NotAppliedError).stored).toBe(false);
    expect(fake.methods()).not.toContain("tools/list");
  });

  it.each([
    ["an older server", { meta: null }],
    ["another protocol", { version: "2024-11-05" }],
    ["an empty listing", { tools: [] }],
  ])("ends the session a failed load opened (%s)", async (_name, served) => {
    const fake = new FakeMcp(served);
    await expect(fake.agent().tools({}, { toolset: "context" }).load()).rejects.toThrow(LoomError);
    expect(fake.methods().at(-1)).toBe("DELETE");
    expect(fake.requests.at(-1)?.headers.get("Mcp-Session-Id")).toBe("s1");
  });

  it("throws NotAppliedError for a reply ceiling with no echo", async () => {
    const fake = new FakeMcp();
    const err = await refused(fake.agent().tools({}, { toolset: "context", replyChars: 20_000 }).load());
    expect((err as NotAppliedError).fields).toEqual(["reply_chars"]);
    expect(fake.requests[0].url.searchParams.get("reply_chars")).toBe("20000");
  });

  it("labels each call as an HTTP call is and adds the scope to its arguments", async () => {
    const fake = new FakeMcp();
    const agent = fake.agent();
    const tools = agent.tools(
      { userId: "u1", sessionId: "s-7", runId: "run-1" },
      { toolset: "core+context", client: "support-app" },
    );
    await tools.execute("loom_search", { query: "q" }, { promptId: "p1", toolCallId: "t1" });
    const bound = agent.tools({ userId: "u1" }, { toolset: "core+context" });
    const routedArgs = { op: "knowledge.catalog", arguments: { query: "x" } };
    await bound.execute("loom_op", routedArgs);
    // The caller's arguments are left as they were.
    expect(routedArgs).toEqual({ op: "knowledge.catalog", arguments: { query: "x" } });
    await bound.execute("loom_op", { op: "help", query: "documents" });
    const [scoped, routed, help] = fake.calls();
    expect(scoped.headers.get("X-Loom-Run-Id")).toBe("run-1");
    expect(scoped.headers.get("x-loom-prompt-id")).toBe("p1");
    expect(scoped.headers.get("x-loom-tool-call-id")).toBe("t1");
    expect(routed.headers.has("X-Loom-Run-Id")).toBe(false);
    for (const call of [scoped, routed]) expect(call.headers.get("x-loom-caller-type")).toBe("sdk");
    expect(scoped.headers.get("X-Loom-Client")).toBe("support-app");
    expect(routed.headers.get("X-Loom-Client")).toBe("loom-sdk");
    // A search reads the caller's home and own namespaces, so it names none.
    expect(args(scoped)).toEqual({ query: "q", user_id: "u1", session_id: "s-7" });
    expect(args(routed)).toEqual({
      op: "knowledge.catalog",
      arguments: { query: "x", user_id: "u1", namespace: "support" },
    });
    // A help call reads only `op` and `query`.
    expect(args(help)).toEqual({ op: "help", query: "documents" });
  });

  it.each(["promptId", "toolCallId"])("refuses a %s a header cannot carry by its name", async (option) => {
    const fake = new FakeMcp();
    const tools = await fake.agent().tools({}, { toolset: "context" }).load();
    const call = tools.execute("loom_fetch", { source_uri: "docs/a.md" }, { [option]: "turn\n1" });
    await expect(call).rejects.toThrow(`/mcp: not sent: the ${option} option holds a character`);
    expect(fake.calls()).toHaveLength(0);
  });

  it("puts the scope's run into a write that names none, as over HTTP", async () => {
    const fake = new FakeMcp();
    const tools = fake.agent().tools({ runId: "run-bound" }, { toolset: "core+context" });
    const written = { op: "memory.set", arguments: { memory_key: "k", value: "v" } };
    await tools.execute("loom_op", written);
    const named = { memory_key: "k", value: "v", run_id: "run-named" };
    await tools.execute("loom_op", { op: "memory.set", arguments: named });
    await tools.execute("loom_search", { query: "q" });
    const [bound, kept, read] = fake.calls();
    expect((args(bound).arguments as Record<string, unknown>).run_id).toBe("run-bound");
    expect(written.arguments).not.toHaveProperty("run_id");
    expect((args(kept).arguments as Record<string, unknown>).run_id).toBe("run-named");
    // A read's `run_id` filters, so the run goes in its header alone.
    expect(args(read)).not.toHaveProperty("run_id");
    for (const call of [bound, kept, read]) expect(call.headers.get("X-Loom-Run-Id")).toBe("run-bound");
  });

  it("runs as the Agent and in its namespace", async () => {
    const fake = new FakeMcp();
    const tools = fake.agent().tools({}, { toolset: "core+context" });
    await tools.execute("loom_fetch", { source_uri: "docs/a.md" });
    await tools.execute("loom_fetch", { source_uri: "docs/a.md", namespace: "team" });
    await tools.execute("loom_search", { query: "q" });
    for (const op of ["knowledge.catalog", "tracker.answer", "code.ask", "search.query"])
      await tools.execute("loom_op", { op, arguments: {} });
    await fake.agent("").tools({}, { toolset: "core+context" }).execute("loom_fetch", { source_uri: "docs/a.md" });
    expect(fake.requests[0].body?.params).toMatchObject({ clientInfo: { name: "bot" } });
    const sent = fake.calls().map(args);
    // A search reads the caller's home and own namespaces: the server drops one it names.
    expect(sent.slice(0, 3).map((a) => a.namespace)).toEqual(["support", "team", undefined]);
    // As the server fills its default: not into a tracker op, nor into a code op.
    expect(sent.slice(3, 7).map((a) => (a.arguments as Record<string, unknown>).namespace)).toEqual([
      "support",
      undefined,
      undefined,
      undefined,
    ]);
    // An Agent that names no namespace leaves the token's default to the server.
    expect(sent[7]).not.toHaveProperty("namespace");
  });

  it("ends the session a handshake in flight opens", async () => {
    const fake = new FakeMcp();
    const tools = fake.agent().tools({}, { toolset: "context" });
    const loading = tools.load();
    await tools.close();
    await loading.catch(() => {});
    const ended = fake.requests.filter((r) => r.rpc === "DELETE");
    expect(ended).toHaveLength(1);
    expect(ended[0].headers.get("Mcp-Session-Id")).toBe("s1");
  });

  it("logs a failure to end the session and never masks the error a block threw", async () => {
    const warned: string[] = [];
    const logger = { debug: () => {}, info: () => {}, warn: (m: string) => warned.push(m), error: () => {} };
    const fake = new FakeMcp();
    let deletes = 0;
    // The server goes away before the session ends.
    const gone = async (input: string, init: RequestInit): Promise<Response> => {
      if (init.method !== "DELETE") return fake.fetch(input, init);
      deletes += 1;
      throw new TypeError("fetch failed");
    };
    const agent = new Agent("acme", "support", "bot", { baseUrl: "http://example.invalid", fetch: gone, logger });
    const tools = await agent.tools({}, { toolset: "context" }).load();
    const run = async () => {
      try {
        await tools.execute("loom_search", { query: "q" });
        throw new Error("the model failed");
      } finally {
        await tools.close();
      }
    };
    await expect(run()).rejects.toThrow("the model failed");
    expect(warned.some((m) => m.includes("ending the MCP session failed"))).toBe(true);
    // The session is forgotten: nothing is sent again.
    await tools.close();
    expect(deletes).toBe(1);
  });

  it("returns a refusal's text unless errors are raised", async () => {
    const refusal = { code: "VALIDATION_FAILED", message: "query is required", status: 422 };
    const fake = new FakeMcp({ onCall: () => toolResult(refusal, "VALIDATION_FAILED: query", true) });
    const agent = fake.agent();
    expect(await agent.tools({}, { toolset: "context" }).execute("loom_search", {})).toBe("VALIDATION_FAILED: query");
    const err = await refused(agent.tools({}, { toolset: "context", raiseErrors: true }).execute("loom_search", {}));
    expect(err).toBeInstanceOf(ValidationError);
    expect((err as ValidationError).code).toBe("VALIDATION_FAILED");
    expect((err as ValidationError).status).toBe(422);
    expect((err as ValidationError).detail.message).toBe("VALIDATION_FAILED: query");
    expect((err as ValidationError).requestId).toBe("rid-1");
  });

  it("throws the class a refusal's code names when it carries no status, with the server's wait", async () => {
    const refusals = [
      { code: "RATE_LIMITED", error: "namespace tier spent", retry_after_s: 7 },
      { code: "VALIDATION_FAILED", error: "arguments must be an object" },
    ];
    const fake = new FakeMcp({ onCall: (_p, n) => toolResult(refusals[n - 1], "refused", true) });
    const tools = fake.agent().tools({}, { toolset: "context", raiseErrors: true });
    const limited = await refused(tools.execute("loom_search", { query: "q" }));
    expect(limited).toBeInstanceOf(RateLimited);
    expect((limited as RateLimited).retryAfterS).toBe(7);
    expect((limited as RateLimited).code).toBe("RATE_LIMITED");
    const invalid = await refused(tools.execute("loom_op", { op: "knowledge.catalog", arguments: ["q"] }));
    expect(invalid).toBeInstanceOf(ValidationError);
    expect((invalid as ValidationError).detail.message).toBe("refused");
  });

  it.each([false, true])(
    "throws for an answer that did not apply a sent field (raiseErrors %s)",
    async (raiseErrors) => {
      const fake = new FakeMcp({
        onCall: (p) =>
          p.name === "loom_search"
            ? toolResult({ results: [], ignored_args: ["contains"] }, "{}")
            : toolResult(undefined, "{}"),
      });
      const tools = fake.agent().tools({}, { toolset: "context", raiseErrors });
      const err = await refused(tools.execute("loom_search", { query: "q", contains: "ERR_QUOTA" }));
      expect((err as NotAppliedError).fields).toEqual(["contains"]);
      // No structured answer is no proof that `items` was read.
      await expect(tools.execute("loom_fetch", { items: [{ source_uri: "docs/a.md" }] })).rejects.toThrow("items");
    },
  );

  it("puts the client's audience into each content call and into no header", async () => {
    // A content answer that echoes the audience the call named, as a server that kept it does.
    const echoed = (p: Record<string, unknown>) => {
      const named = p.arguments as Record<string, unknown>;
      const inner = (p.name === "loom_op" ? named.arguments : named) as Record<string, unknown>;
      return toolResult({ found: true, audience: inner.audience }, "ok");
    };
    const fake = new FakeMcp({ onCall: echoed });
    const tools = await fake.agent("support", "group:support").tools({}, { toolset: "core+context" }).load();
    await tools.execute("loom_search", { query: "q" });
    await tools.execute("loom_fetch", { source_uri: "docs/a.md", audience: "Group:Support" });
    // An op that answers no content takes none.
    for (const op of ["knowledge.catalog", "agents.connected"]) await tools.execute("loom_op", { op, arguments: {} });
    await tools.close();
    const [search, fetch, catalog, connected] = fake.calls().map(args);
    expect([search.audience, fetch.audience]).toEqual(["group:support", "group:support"]);
    const routed = [catalog, connected].map((a) => (a.arguments as Record<string, unknown>).audience);
    expect(routed).toEqual(["group:support", undefined]);
    const mcp = fake.requests.filter((r) => r.url.pathname === "/mcp");
    expect(mcp.length).toBeGreaterThan(0);
    expect(mcp.some((r) => r.headers.has("X-Loom-Audience"))).toBe(false);
  });

  it("puts a withAudience Agent's audience into its content calls and refuses its instructions", async () => {
    const fake = new FakeMcp({
      onCall: (p) => toolResult({ found: true, audience: (p.arguments as Record<string, unknown>).audience }, "ok"),
    });
    await fake.agent().withAudience("group:support", async (scoped) => {
      const tools = await scoped.tools({}, { toolset: "context" }).load();
      await tools.execute("loom_search", { query: "q" });
      expect(() => tools.instructions).toThrow("instructions hold the caller's own profile");
      await tools.close();
    });
    expect(args(fake.calls()[0]).audience).toBe("group:support");
  });

  it.each([false, true])(
    "throws for a content answer without the audience echo (raiseErrors %s)",
    async (raiseErrors) => {
      const fake = new FakeMcp({ onCall: () => toolResult({ found: true }, "ok") });
      const tools = fake.agent("support", "group:support").tools({}, { toolset: "context", raiseErrors });
      const err = await refused(tools.execute("loom_fetch", { source_uri: "docs/a.md" }));
      expect(err).toBeInstanceOf(NotAppliedError);
      expect((err as NotAppliedError).fields).toEqual(["audience"]);
      await expect(tools.execute("loom_op", { op: "knowledge.catalog", arguments: {} })).rejects.toThrow(
        NotAppliedError,
      );
    },
  );

  it("throws for a call that names another audience than the client's", async () => {
    const fake = new FakeMcp({ onCall: (p) => toolResult({ found: true, audience: "public" }, String(p.name)) });
    const tools = fake.agent("support", "group:support").tools({}, { toolset: "context" });
    await expect(tools.execute("loom_search", { query: "q", audience: "user:alice" })).rejects.toThrow(
      'loom_search names audience "user:alice", but this Agent\'s calls are read for "group:support"',
    );
    expect(fake.calls()).toHaveLength(0);
    // A client without one sends the call's own as it is.
    await fake.agent().tools({}, { toolset: "context" }).execute("loom_search", { query: "q", audience: "public" });
    expect(args(fake.calls()[0]).audience).toBe("public");
  });

  it.each([[""], [[]], [false], [0], [null]])(
    "puts the audience and the scope into an empty loom_op arguments value (%j)",
    async (empty) => {
      // The server reads an empty `arguments` value as no arguments and runs the op.
      const echoed = (p: Record<string, unknown>) => {
        const inner = (p.arguments as Record<string, unknown>).arguments as Record<string, unknown>;
        return toolResult({ found: true, audience: inner.audience }, "ok");
      };
      const fake = new FakeMcp({ onCall: echoed });
      const tools = fake.agent("support", "group:support").tools({ userId: "u1" }, { toolset: "context" });
      await tools.execute("loom_op", { op: "knowledge.catalog", arguments: empty });
      expect(args(fake.calls()[0]).arguments).toEqual({
        user_id: "u1",
        namespace: "support",
        audience: "group:support",
      });
    },
  );

  it("sends loom_op arguments that are neither empty nor an object as they are", async () => {
    // The server refuses them, and its refusal says why.
    const refusal = { code: "VALIDATION_FAILED", error: "loom_op 'arguments' must be a JSON object" };
    const fake = new FakeMcp({ onCall: () => toolResult(refusal, "nothing ran", true) });
    const tools = fake.agent("support", "group:support").tools({ userId: "u1" }, { toolset: "context" });
    expect(await tools.execute("loom_op", { op: "knowledge.catalog", arguments: ["q"] })).toBe("nothing ran");
    expect(args(fake.calls()[0]).arguments).toEqual(["q"]);
  });

  it("returns a long result whole", async () => {
    const long = "x".repeat(30_000);
    const fake = new FakeMcp({ onCall: () => toolResult({ found: true }, long) });
    expect(await fake.agent().tools({}, { toolset: "context" }).execute("loom_fetch", "{}")).toBe(long);
  });

  it("waits for a call's answer as long as an HTTP call of its op does", async () => {
    // `loom_query` runs `live.query`, which declares a 130 s client timeout; `loom_fetch`'s
    // op declares none and keeps the client's 60 s.
    const query = { name: "loom_query", description: "Run live operations.", inputSchema: { type: "object" } };
    const fake = new FakeMcp({ tools: [...LISTING, query] });
    let sent!: () => void;
    const bothSent = new Promise<void>((resolve) => {
      sent = resolve;
    });
    let calls = 0;
    // A `tools/call` the server never answers: it ends when its request is aborted.
    const fetch = (input: string, init: RequestInit): Promise<Response> => {
      if (!String(init.body ?? "").includes('"tools/call"')) return fake.fetch(input, init);
      if (++calls === 2) sent();
      return new Promise((_resolve, reject) => {
        init.signal?.addEventListener("abort", () => reject(new DOMException("aborted", "AbortError")));
      });
    };
    const agent = new Agent("acme", "support", "bot", { baseUrl: "http://example.invalid", fetch, logLevel: "off" });
    const tools = await agent.tools({}, { toolset: "context" }).load();
    vi.useFakeTimers();
    try {
      const settled: string[] = [];
      const outcomes = ["loom_query", "loom_fetch"].map((name) =>
        refused(tools.execute(name, {})).finally(() => settled.push(name)),
      );
      await bothSent;
      await vi.advanceTimersByTimeAsync(60_000);
      expect(settled).toEqual(["loom_fetch"]);
      await vi.advanceTimersByTimeAsync(70_000);
      expect(settled).toEqual(["loom_fetch", "loom_query"]);
      const [queried, fetched] = await Promise.all(outcomes);
      expect(queried).toBeInstanceOf(TimeoutError);
      expect((queried as Error).message).toContain("130000 ms");
      expect(fetched).toBeInstanceOf(TimeoutError);
    } finally {
      vi.useRealTimers();
    }
  });

  it("names no tool the verbs name", async () => {
    const agent = new FakeMcp().agent();
    const tools = await agent.tools({}, { toolset: "context" }).load();
    const names = [...tools.definitions(), ...agent.tools().definitions()].map((d) => d.name);
    expect(new Set(names).size).toBe(names.length);
  });

  it("keeps the initialize instructions for the model's system prompt", async () => {
    const primer = "Search before you answer. Profile: prefers short replies.";
    const tools = new FakeMcp({ instructions: primer }).agent().tools({}, { toolset: "context" });
    expect(() => tools.instructions).toThrow("call `await tools.load()` before instructions");
    expect((await tools.load()).instructions).toBe(primer);
    expect((await new FakeMcp().agent().tools({}, { toolset: "context" }).load()).instructions).toBe("");
  });

  it("throws for a tool that runs no op and for the instructions with an audience", async () => {
    // `loom_activate` answers the primer, and the instructions hold the caller's own
    // profile: no audience narrows either.
    const activate = { name: "loom_activate", description: "Read the primer.", inputSchema: { type: "object" } };
    const fake = new FakeMcp({ tools: [...LISTING, activate], instructions: "the primer" });
    const tools = await fake.agent("support", "group:support").tools({}, { toolset: "core+context" }).load();
    await expect(tools.execute("loom_activate", {})).rejects.toThrow(
      'loom_activate runs no op this SDK can keep to an audience, and this Agent\'s calls are read for "group:support"',
    );
    expect(() => tools.instructions).toThrow("instructions hold the caller's own profile, which no audience narrows");
    // A help call reads the op catalog, which holds no content.
    expect(await tools.execute("loom_op", { op: "help" })).toBe("ok");
    expect(fake.calls().map((c) => (c.body?.params as { name?: unknown } | undefined)?.name)).toEqual(["loom_op"]);
    await tools.close();
    const plain = await fake.agent().tools({}, { toolset: "core+context" }).load();
    expect(await plain.execute("loom_activate", {})).toBe("ok");
    expect(plain.instructions).toBe("the primer");
    await plain.close();
  });

  it("throws for an op newer than this SDK with an audience, by its own tool or through loom_op", async () => {
    // Such an op has no applied check to show its answer kept to the audience.
    const newer = { name: "loom_newer", description: "A newer tool.", inputSchema: { type: "object" } };
    const fake = new FakeMcp({ tools: [...LISTING, newer] });
    const tools = await fake.agent("support", "group:support").tools({}, { toolset: "core+context" }).load();
    await expect(tools.execute("loom_newer", {})).rejects.toThrow(
      'loom_newer runs no op this SDK can keep to an audience, and this Agent\'s calls are read for "group:support"',
    );
    await expect(tools.execute("loom_op", { op: "reports.newer_op", arguments: {} })).rejects.toThrow(
      'loom_op names "reports.newer_op", no op this SDK can keep to an audience',
    );
    expect(fake.calls()).toEqual([]);
    await tools.close();
    const plain = await fake.agent().tools({}, { toolset: "core+context" }).load();
    expect(await plain.execute("loom_newer", {})).toBe("ok");
    expect(await plain.execute("loom_op", { op: "reports.newer_op", arguments: {} })).toBe("ok");
    expect(await plain.execute("loom_op", { op: "tracker.newer_op", arguments: {} })).toBe("ok");
    // With no namespace added: the server may fill none into such an op, as into a tracker or code op.
    expect(fake.calls().map(args)).toEqual([
      {},
      { op: "reports.newer_op", arguments: {} },
      { op: "tracker.newer_op", arguments: {} },
    ]);
    await plain.close();
  });

  it("throws for an unloaded or an empty listing", async () => {
    const tools = new FakeMcp({ tools: [] }).agent().tools({}, { toolset: "context" });
    expect(() => tools.definitions()).toThrow("call `await tools.load()` before definitions()");
    expect(() => tools.has("loom_fetch")).toThrow("call `await tools.load()` before has()");
    await expect(tools.listingSha256()).rejects.toThrow("call `await tools.load()` before listingSha256()");
    await expect(tools.load()).rejects.toThrow("toolset context lists no tools on this server");
  });

  it("throws for an unlisted tool and a JSON-RPC error", async () => {
    const error = { code: -32602, message: "reply_chars on the connection URL must be..." };
    const fake = new FakeMcp({
      onCall: () =>
        new Response(JSON.stringify({ jsonrpc: "2.0", id: 9, error }), {
          headers: { "Content-Type": "application/json" },
        }),
    });
    const tools = fake.agent().tools({}, { toolset: "context" });
    await expect(tools.execute("loom_recall", { query: "q" })).rejects.toThrow(
      "loom_recall is not listed on toolset context",
    );
    const err = await refused(tools.execute("loom_search", { query: "q" }));
    expect((err as LoomError).message).toContain("MCP error -32602");
    expect((err as LoomError).detail.rpc_code).toBe(-32602);
  });

  // A consent refusal as the server's MCP answers carry it: its step names the link, and the
  // body holds none (server/transport/mcp_refusals.py, server_failure).
  const consentLink = "https://loom.example/consent/abc";
  const consentRefusal = {
    code: "AUTH_INVALID",
    message: "Consent needed.",
    reason: "delegation_required",
    category: "auth",
    retryable: false,
    next_step:
      "Show `consent_link` to the person the call acts for, and only to that person, then retry after they consent.",
    status: 401,
  };

  it.each([false, true])("throws DelegationRequired for a consent refusal (raiseErrors %s)", async (raiseErrors) => {
    const message = "loom_search failed. AUTH_INVALID (delegation_required): Consent needed.";
    const error = { code: -32000, message, data: consentRefusal };
    const fake = new FakeMcp({
      onCall: () =>
        new Response(JSON.stringify({ jsonrpc: "2.0", id: 9, error }), {
          headers: { "Content-Type": "application/json" },
        }),
    });
    const tools = fake.agent().tools({}, { toolset: "context", raiseErrors });
    const err = await refused(tools.execute("loom_search", { query: "q" }));
    expect(err).toBeInstanceOf(DelegationRequired);
    expect((err as DelegationRequired).reason).toBe("delegation_required");
    expect((err as DelegationRequired).consentLink).toBe("");
  });

  it("returns a consent refusal's text without its link unless errors are raised", async () => {
    const text = `AUTH_INVALID (delegation_required): Consent needed. Next: ${consentRefusal.next_step}`;
    const body = { ...consentRefusal, consent_link: consentLink };
    const agent = new FakeMcp({ onCall: () => toolResult(body, text, true) }).agent();
    const said = await agent.tools({}, { toolset: "context" }).execute("loom_search", { query: "q" });
    expect(said).toBe(text);
    expect(said).not.toContain(consentLink);
    const err = await refused(agent.tools({}, { toolset: "context", raiseErrors: true }).execute("loom_search", {}));
    expect(err).toBeInstanceOf(DelegationRequired);
    expect((err as DelegationRequired).consentLink).toBe(consentLink);
    expect((err as DelegationRequired).reason).toBe("delegation_required");
    expect((err as DelegationRequired).message).not.toContain(consentLink);
  });

  it("throws a Loom code's typed error for a JSON-RPC error that names one", async () => {
    const error = { code: -32000, message: "internal", data: { code: "INTERNAL_ERROR", outcome_unknown: true } };
    const fake = new FakeMcp({
      onCall: () =>
        new Response(JSON.stringify({ jsonrpc: "2.0", id: 9, error }), {
          headers: { "Content-Type": "application/json" },
        }),
    });
    const err = await refused(fake.agent().tools({}, { toolset: "context" }).execute("loom_search", { query: "q" }));
    expect(err).toBeInstanceOf(BackendUnavailable);
    expect((err as LoomError).code).toBe("INTERNAL_ERROR");
    expect((err as LoomError).detail.rpc_code).toBe(-32000);
  });

  it("refuses a streamed answer and cancels its body", async () => {
    let cancelled = false;
    const fetch = async () => {
      const body = new ReadableStream({
        start: (controller) => controller.enqueue(new TextEncoder().encode("event: message\n")),
        cancel: () => {
          cancelled = true;
        },
      });
      return new Response(body, {
        status: 200,
        headers: { "Content-Type": "text/event-stream", "X-Request-Id": "rid-9" },
      });
    };
    const agent = new Agent("acme", "support", "bot", { baseUrl: "http://example.invalid", fetch, logLevel: "off" });
    const err = await refused(agent.tools({}, { toolset: "context" }).load());
    expect((err as LoomError).message).toContain("answered MCP as a stream");
    expect((err as LoomError).requestId).toBe("rid-9");
    expect(cancelled).toBe(true);
  });

  it("collapses punctuation and trims both ends before the agent id limit and alias lookup", () => {
    const edge = "-".repeat(5000);
    expect(mcpAgent(edge)).toBe("");
    expect(mcpAgent(`${edge}Codex__MCP...Client${edge}`)).toBe("codex");
    expect(mcpAgent(`${edge}${"a".repeat(63)}__b${edge}`)).toBe(`${"a".repeat(63)}-`);
  });

  it("warns when the server would file the Agent's calls under another agent id", () => {
    const warned: string[] = [];
    const logger = { debug: () => {}, info: () => {}, warn: (m: string) => warned.push(m), error: () => {} };
    const agent = (name: string) =>
      new Agent("acme", "support", name, { baseUrl: "http://example.invalid", fetch: new FakeMcp().fetch, logger });
    agent("support-bot").tools({}, { toolset: "context" });
    expect(warned).toEqual([]);
    agent("Helpdesk_Bot").tools({}, { toolset: "context" });
    expect(warned).toHaveLength(1);
    expect(warned[0]).toContain('agent name "Helpdesk_Bot" is not an MCP agent id');
    expect(warned[0]).toContain('ledgered as "helpdesk-bot"');
    agent("codex-mcp-client").tools({}, { toolset: "context" });
    expect(warned).toHaveLength(2);
    expect(warned[1]).toContain('ledgered as "codex"');
  });

  it("throws for a listing that does not end", async () => {
    const many = Array.from({ length: 21 }, (_, i) => ({ ...LISTING[0], name: `tool_${i}` }));
    const tools = new FakeMcp({ tools: many, pages: 21 }).agent().tools({}, { toolset: "context" });
    await expect(tools.load()).rejects.toThrow("tools/list did not end within 20 pages");
  });

  it.each([
    [{ toolset: "context", only: ["loom_recall"] }, "apply to Loom's verbs"],
    [{ toolset: "context", codeNamespace: "repo" }, "apply to Loom's verbs"],
    [{ toolset: "context", maxResultChars: 100 }, "apply to Loom's verbs"],
    [{ raiseErrors: true }, "apply to a toolset's tools"],
    [{ replyChars: 20_000 }, "apply to a toolset's tools"],
    [{ client: "support-app" }, "apply to a toolset's tools"],
    [{ toolset: "context", client: "support\napp" }, "/mcp: not sent: the client option holds a character"],
    [{ toolset: "" }, "toolset must name an MCP listing"],
    [{ toolset: "x".repeat(65) }, "toolset must name an MCP listing"],
    [{ toolset: "+" }, "toolset must name an MCP listing"],
    [{ toolset: "context", replyChars: 0 }, "replyChars must be a whole number"],
    [{ toolset: "context", replyChars: 1.5 }, "replyChars must be a whole number"],
    [{ toolset: "context", replyChars: 1_000_001 }, "replyChars must be a whole number from 1 to 1,000,000"],
  ])("holds the argument rules both ways (%j)", (opts, message) => {
    const agent = new FakeMcp().agent();
    expect(() => agent.tools({}, opts as never)).toThrow(message);
    expect(agent.tools()).toBeInstanceOf(AgentTools);
    expect(agent.tools({}, { toolset: "core+context" })).toBeInstanceOf(ToolsetTools);
  });

  it.each([
    [{ userId: "u1" }, {}],
    [{ runId: "r1" }, {}],
    [{}, { only: ["loom_recall"] as const }],
    [{}, { maxResultChars: 100 }],
    [{}, { codeNamespace: "repo" }],
  ])("serves a framework the given tools and refuses the verbs' options beside them (%j %j)", async (scope, opts) => {
    const agent = new FakeMcp().agent();
    const tools = await agent.tools({}, { toolset: "context" }).load();
    expect(frameworkTools(agent, {}, { tools })).toBe(tools);
    expect(() => frameworkTools(agent, scope, { ...opts, tools })).toThrow(
      "apply to Loom's verbs; tools carries its own scope and limits",
    );
    expect(frameworkTools(agent, scope, opts)).toBeInstanceOf(AgentTools);
  });

  it("refuses an agentId beside a toolset", () => {
    const agent = new FakeMcp().agent();
    expect(() => agent.tools({ agentId: "other" }, { toolset: "context" })).toThrow("agentId applies to Loom's verbs");
  });

  it("hashes the listing with each number as the server printed it", async () => {
    const listText =
      '{"tools":[{"name":"loom_memory_set","description":"Store a fact.","inputSchema":' +
      '{"type":"object","properties":{"confidence":{"type":"number","minimum":0.0,"maximum":1.0}}}}]}';
    const tools = await new FakeMcp({ listText }).agent().tools({}, { toolset: "core+context" }).load();
    const rows =
      '[["loom_memory_set","Store a fact.",' +
      '{"properties":{"confidence":{"maximum":1.0,"minimum":0.0,"type":"number"}},"type":"object"}]]';
    expect(await tools.listingSha256()).toBe(createHash("sha256").update(rows, "utf8").digest("hex"));
    // The definitions hold the numbers JSON reads.
    expect(tools.definitions()[0].parameters).toEqual({
      type: "object",
      properties: { confidence: { type: "number", minimum: 0, maximum: 1 } },
    });
  });
});

interface Vector {
  name: string;
  value?: unknown;
  text?: string;
  json: string;
}

interface ListingVector {
  name: string;
  /** A `tools/list` result as a server prints it. */
  text: string;
  /** The server's `listing_hash` of it. */
  sha256: string;
}

// The Python tests check each digest against the server's `listing_hash`.
const LISTINGS: ListingVector[] = JSON.parse(
  readFileSync(new URL("../../testdata/listing_hash_vectors.json", import.meta.url), "utf8"),
);

describe("listingSha256", () => {
  it.each(LISTINGS.map((v) => [v.name, v] as const))(
    "hashes the shared listing as the server does: %s",
    async (_name, vector) => {
      const tools = await new FakeMcp({ listText: vector.text }).agent().tools({}, { toolset: "core+context" }).load();
      expect(await tools.listingSha256()).toBe(vector.sha256);
    },
  );
});

// The Python SDK and the benchmark harness print the same file alike.
const VECTORS: Vector[] = JSON.parse(
  readFileSync(new URL("../../testdata/canonical_json_vectors.json", import.meta.url), "utf8"),
);

describe("canonicalJson", () => {
  it.each(VECTORS.map((v) => [v.name, v] as const))("prints the shared vector: %s", (_name, vector) => {
    const value = vector.text !== undefined ? keepingNumbers(vector.text) : vector.value;
    expect(canonicalJson(value)).toBe(vector.json);
  });
});
