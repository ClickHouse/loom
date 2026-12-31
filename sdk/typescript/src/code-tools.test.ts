/** Model code lookup stays within application scope and returns budgeted valid evidence. */
import { describe, expect, it } from "vitest";
import { Agent } from "./agent.js";
import { LoomClient } from "./client.js";
import { fitCodeResult } from "./code-tools.js";
import { Transport } from "./transport.js";

function harness(data: unknown, status = 200) {
  const calls: Array<{ op: string; body: Record<string, unknown> }> = [];
  const fetch = async (url: string, init: RequestInit) => {
    calls.push({ op: url.split("/v1/")[1], body: JSON.parse(String(init.body)) });
    return new Response(JSON.stringify(data), { status, headers: { "X-Request-Id": "code-result-123" } });
  };
  const agent = new Agent(
    "acme",
    "memory-home",
    "coder",
    new LoomClient(new Transport({ baseUrl: "http://x", fetch, logLevel: "off" })),
  );
  return { agent, calls };
}

describe("opt-in code tools", () => {
  it("preserves defaults and formats the explicit code tool in each provider shape", () => {
    const { agent, calls } = harness({});
    expect(agent.tools().definitions()).toHaveLength(6);
    expect(() => agent.tools({}, { only: ["loom_code_lookup"] })).toThrow(/requires codeNamespace/);
    const tools = agent.tools({}, { codeNamespace: "code-repo", only: ["loom_code_lookup"] });
    expect(tools.definitions()).toMatchObject([
      { name: "loom_code_lookup", parameters: { required: ["kind", "target"], additionalProperties: false } },
    ]);
    expect(tools.definitions("anthropic")[0]).toHaveProperty("input_schema");
    expect(tools.definitions("openai")[0].function.name).toBe("loom_code_lookup");
    expect(agent.tools({}, { codeNamespace: "code-repo" }).definitions()).toHaveLength(7);
    expect(agent.tools({}, { codeNamespace: "code-repo" }).definitions()[0].name).toBe("loom_code_lookup");
    expect(() => agent.tools({}, { codeNamespace: " " })).toThrow();
    expect(() => agent.tools({}, { codeNamespace: "code-repo", maxResultChars: 255 })).toThrow();
    expect(calls).toEqual([]);
  });

  it.each(["Foo::~Foo", "Foo::operator()", "src/Foo.cpp:123"])(
    "accepts common C++/path references %s at three caller hops",
    async (target) => {
      const { agent, calls } = harness({ edges: [], epistemic: "lower_bound" });
      await agent
        .tools({}, { codeNamespace: "code-repo" })
        .execute("loom_code_lookup", { kind: "callers", target, depth: 3 });
      expect(calls[0].body).toMatchObject({ name: target, depth: 3 });
    },
  );

  it("preserves scope on authorization refusal without trying another namespace", async () => {
    const { agent, calls } = harness({ detail: { code: "FORBIDDEN", message: "denied" } }, 403);
    await expect(
      agent.tools({}, { codeNamespace: "code-repo" }).execute("loom_code_lookup", { kind: "symbol", target: "pkg.fn" }),
    ).rejects.toThrow();
    expect(calls).toHaveLength(1);
    expect(calls[0].body.namespace).toBe("code-repo");
    expect(agent.namespace).toBe("memory-home");
  });

  it.each([
    ["symbol", "src.flask.blueprints::Blueprint::__init__", undefined, {}],
    ["search", "How are nested blueprints registered?", undefined, { top_k: 3 }],
    ["callers", "DB::Context::getSettingsRef", 2, { depth: 2, max_nodes: 20 }],
    ["impact", "std::vector<int>::push_back", 2, { depth: 2, per_hop_limit: 20 }],
  ])(
    "dispatches %s via actual metadata transport without changing memory scope",
    async (kind, target, depth, fields) => {
      const data = {
        ambiguous: true,
        candidates: ["pkg.Other"],
        epistemic: "lower_bound",
        causes: ["treesitter_only_files"],
        as_of: { git_head: "abc123" },
      };
      const { agent, calls } = harness(data);
      const tools = agent.tools({ userId: "u", sessionId: "s" }, { codeNamespace: "code-repo" });
      const out = JSON.parse(await tools.execute("loom_code_lookup", { kind, target, ...(depth ? { depth } : {}) }));
      expect(out).toEqual({
        op: `code.${kind}`,
        request_id: "code-result-123",
        scope: { org: "acme", namespace: "code-repo" },
        data,
      });
      expect(calls[0]).toMatchObject({
        op: `code.${kind}`,
        body: { org: "acme", namespace: "code-repo", agent: "coder", user_id: "u", include_lessons: false, ...fields },
      });
      expect(calls[0].body[kind === "search" ? "query" : "name"]).toBe(target);
      if (kind === "symbol")
        expect(calls[0].body).toMatchObject({
          include_history: false,
          include_examples: false,
          uses: false,
          uses_brief: false,
        });
      await tools.execute("loom_note", { addition: "keep this in memory" });
      expect(calls.at(-1)?.body.namespace).toBe("memory-home");
    },
  );

  it.each([
    { org: "other" },
    { namespace: "other" },
    { op: "memory.set" },
    { token_budget: 9999 },
    { lesson_namespaces: ["private"] },
  ])("rejects model scope/op/budget injection %j before network", async (extra) => {
    const { agent, calls } = harness({});
    await expect(
      agent
        .tools({}, { codeNamespace: "code-repo" })
        .execute("loom_code_lookup", { kind: "symbol", target: "pkg.fn", ...extra }),
    ).rejects.toThrow(/unexpected/);
    expect(calls).toEqual([]);
  });

  it.each([
    { kind: "callers", target: "who calls this function" },
    { kind: "symbol", target: "where is this function" },
    { kind: "impact", target: "what might break" },
    { kind: "impact", target: "pkg.fn", depth: 3 },
    { kind: "symbol", target: "pkg.fn", depth: 2 },
    { kind: "callers", target: "pkg.fn", depth: 4 },
  ])("rejects invalid references/depth %j before network", async (args) => {
    const { agent, calls } = harness({});
    await expect(agent.tools({}, { codeNamespace: "code-repo" }).execute("loom_code_lookup", args)).rejects.toThrow();
    expect(calls).toEqual([]);
  });

  it("elides whole bodies honestly and leaves larger configured budgets intact", async () => {
    const unit = {
      path: "src/code.py",
      start_line: 5,
      end_line: 90,
      body: `def work():\n${"    pass\n".repeat(300)}`,
      elided: false,
      tier: "treesitter",
    };
    const data = {
      definitions: [unit],
      ambiguous: false,
      as_of: { git_head: "abc123" },
      epistemic: "lower_bound",
      causes: ["treesitter_only_files"],
    };
    const { agent } = harness(data);
    const text = await agent
      .tools({}, { codeNamespace: "code-repo", maxResultChars: 900 })
      .execute("loom_code_lookup", { kind: "symbol", target: "pkg.fn" });
    const out = JSON.parse(text);
    expect(text.length).toBeLessThanOrEqual(900);
    expect(out.data).toEqual({ ...data, definitions: [{ ...unit, body: "", elided: true }] });
    expect(out.request_id).toBe("code-result-123");
    expect(out.client_truncation).toMatchObject({ omitted_bodies: 1, insufficient: true });
    const full = JSON.parse(
      await agent
        .tools({}, { codeNamespace: "code-repo", maxResultChars: 12000 })
        .execute("loom_code_lookup", { kind: "symbol", target: "pkg.fn" }),
    );
    expect(full.data).toEqual(data);
    expect(full).not.toHaveProperty("client_truncation");
  });

  it.each([{ lexical_rank: 1 }, { vector_rank: 1 }, { via: "definition" }, { via: "symbol" }])(
    "keeps a leading match %j after an oversized result in one lookup",
    async (lead) => {
      const first = { path: "run.py", body: "    work()\n".repeat(900), elided: false };
      const check = {
        ...lead,
        symbol: "app::check",
        callees: [{ name: "app::check" }],
        path: "check.py",
        body: "if paused:\n    return False\n",
      };
      const other = { path: "other.py", body: "def check(): pass", vector_rank: 9 };
      const { agent, calls } = harness({ results: [first, check, other], partial: true });
      const text = await agent
        .tools({}, { codeNamespace: "code-repo" })
        .execute("loom_code_lookup", { kind: "search", target: "When does work pause?" });
      expect(calls).toHaveLength(1);
      expect(JSON.parse(text)).toMatchObject({
        data: {
          results: [{ ...first, body: "", elided: true }, check, { ...other, body: "", elided: true }],
          partial: true,
        },
        client_truncation: { reason: "max_result_chars", insufficient: true, omitted_bodies: 2, omitted_rows: {} },
      });
    },
  );

  it("does not restore a wrapper alone", () => {
    const target = { symbol: "pkg.app::run", body: "pass\n".repeat(500) };
    const wrapper = {
      symbol: "pkg.helpers::run",
      via: "definition",
      body: "return app.run(options)",
      callees: [{ name: target.symbol }],
    };
    const reply = { data: { results: [target, wrapper] } };
    const out = JSON.parse(fitCodeResult(reply, 480));
    expect(out.data.results).toMatchObject([{ body: "" }, { body: "" }]);
    expect(out.client_truncation.omitted_bodies).toBe(2);
  });

  it("charges escaped bodies in rank order", () => {
    const big = { path: "base.py", body: "x".repeat(1000) };
    const second = { path: "a.py", lexical_rank: 1, body: 'return "😀"\n'.repeat(12) };
    const last = { path: "b.py", vector_rank: 1, body: "y".repeat(150), elided: false };
    const reply = { data: { results: [big, second, last] } };
    const wire = JSON.stringify(reply);
    const expected = {
      data: { results: [{ ...big, body: "", elided: true }, second, { ...last, body: "", elided: true }] },
      client_truncation: { reason: "max_result_chars", insufficient: true, omitted_bodies: 2, omitted_rows: {} },
    };
    const limit = JSON.stringify(expected).length;
    expect(JSON.parse(fitCodeResult(reply, limit))).toEqual(expected);
    const narrower = JSON.parse(fitCodeResult(reply, limit - 1));
    expect(narrower.data.results).toEqual([
      { ...big, body: "", elided: true },
      { ...second, body: "", elided: true },
      last,
    ]);
    expect(JSON.stringify(reply)).toBe(wire);
  });

  it("elides whole rows and returns explicit insufficiency when metadata cannot fit", async () => {
    const edge = { path: "src/code.py", line: 9, tier: "treesitter", confidence: 0.8, from_symbol: "p".repeat(180) };
    const { agent } = harness({
      edges: Array(20).fill(edge),
      counts_floor: true,
      epistemic: "lower_bound",
      causes: ["truncated"],
      truncated: true,
    });
    const text = await agent
      .tools({}, { codeNamespace: "code-repo", maxResultChars: 900 })
      .execute("loom_code_lookup", { kind: "callers", target: "pkg.fn" });
    const out = JSON.parse(text);
    expect(text.length).toBeLessThanOrEqual(900);
    expect(out.data.counts_floor).toBe(true);
    expect(out.data.edges.every((row: unknown) => JSON.stringify(row) === JSON.stringify(edge))).toBe(true);
    expect(out.data.edges.length + out.client_truncation.omitted_rows.edges).toBe(20);
    const other = harness({ note: "long uncertainty ".repeat(1000) }).agent;
    const small = await other
      .tools({}, { codeNamespace: "code-repo", maxResultChars: 256 })
      .execute("loom_code_lookup", { kind: "symbol", target: "pkg.fn" });
    expect(small.length).toBeLessThanOrEqual(256);
    expect(JSON.parse(small)).toMatchObject({ client_truncation: { insufficient: true, metadata_omitted: true } });
    expect(JSON.parse(small)).not.toHaveProperty("data");
  });

  it("keeps the transport reply intact for reuse", () => {
    const results = [
      { path: "a.py", body: "α", elided: false },
      { path: "b.py", body: "😀".repeat(400) },
    ];
    const data = {
      results,
      has_more: true,
      next_cursor: "p".repeat(99),
      retrieval_work: { stage_ms_vector: 16, vector_leg_failed: 1 },
    };
    const reply = { op: "code.search", data };
    const wire = JSON.stringify(reply);
    const cut = JSON.parse(fitCodeResult(reply, 640));
    expect(cut.data).toEqual({ ...data, results: [results[0], { ...results[1], body: "", elided: true }] });
    expect(cut.client_truncation.omitted_bodies).toBe(1);
    const narrow = JSON.parse(fitCodeResult(reply, 360));
    expect(narrow.client_truncation.omitted_rows.results).toBeGreaterThan(0);
    expect(fitCodeResult(reply, 8000)).toBe(wire);
    expect(JSON.stringify(reply)).toBe(wire);
  });
});
