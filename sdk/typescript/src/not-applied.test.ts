import { afterEach, describe, expect, it, vi } from "vitest";
import { LoomClient } from "./client.js";
import { LoomError, NotAppliedError, OlderReplicaError } from "./errors.js";
import { OP_BY_NAME } from "./generated/ops.js";
import { checkApplied, notApplied, sentFields } from "./not-applied.js";
import { ASSISTANT_ROUTE, type CallResult, Transport } from "./transport.js";

// What an older replica answers: the write stored, no `outcome`, the field named.
const N1_UPSERT = { doc_id: "d", chunks_created: 1, ignored_args: ["expected_revision"] };
// What an older replica answers a bulk add: no `outcomes`, the entry field dropped unnamed.
const N1_BULK = { written: [{ source_uri: "a", doc_id: "d", chunks_created: 1 }] };
const N_UPSERT = { doc_id: "d", outcome: "published", revision: 7, written: true };
const N_BULK = { ...N1_BULK, outcomes: [{ source_uri: "a", outcome: "published", revision: 1 }] };
const GUARDED_ENTRY = { content: "x", source_uri: "a", expected_revision: 0 };

function transport(answer: unknown, headers?: Record<string, string>) {
  const fetch = async () => new Response(JSON.stringify(answer), { status: 200, headers: { "X-Request-Id": "rid-1" } });
  return new Transport({ baseUrl: "http://loom.test/", apiKey: "k", fetch, retry: { maxAttempts: 1 }, headers });
}

function result(data: unknown): CallResult<unknown> {
  return {
    data,
    status: 200,
    requestId: "rid-1",
    schemaVersion: "",
    serverTimingMs: undefined,
    rateLimit: undefined,
    attempts: 1,
  };
}

describe("an answer that did not apply a sent field", () => {
  it.each(["knowledge.add", "knowledge.upsert", "knowledge.delete", "knowledge.update_metadata"])(
    "a guarded %s an older replica stored throws OlderReplicaError",
    async (op) => {
      const err = await transport(N1_UPSERT)
        .post(op, { source_uri: "a", expected_revision: 6 })
        .catch((e: unknown) => e);
      expect(err).toBeInstanceOf(OlderReplicaError);
      expect(err).toBeInstanceOf(NotAppliedError);
      expect(err).toBeInstanceOf(LoomError);
      const raised = err as OlderReplicaError;
      expect([raised.fields, raised.field, raised.stored]).toEqual([["expected_revision"], "expected_revision", true]);
      expect([raised.code, raised.requestId, raised.op, raised.status]).toEqual([
        "GUARD_NOT_APPLIED",
        "rid-1",
        op,
        200,
      ]);
      expect([raised.category, raised.retryable]).toEqual(["dependency", false]);
      expect(raised.message).toBe(
        `${op}: stored without the expected_revision check by an older replica; read it back`,
      );
    },
  );

  it("a guarded bulk add answered without outcomes throws", async () => {
    const body = { entries: [{ content: "y", source_uri: "b" }, GUARDED_ENTRY] };
    const err = await transport(N1_BULK)
      .post("knowledge.bulk_add", body)
      .catch((e: unknown) => e);
    expect(err).toBeInstanceOf(OlderReplicaError);
    expect((err as OlderReplicaError).fields).toEqual(["expected_revision"]);
  });

  it.each([
    ["memory.import", { value: "a" }, { totals: { written: 2 }, results: [] }],
    ["memory.bulk_set", { memory_key: "a", value: "a" }, { written: [] }],
    ["knowledge.bulk_add", { source_uri: "a", content: "a" }, { written: [] }],
  ])("a bulk write whose entries' labels an older server dropped throws: %s", async (op, entry, older) => {
    const body = { entries: [{ ...entry, labels: [] }, entry] };
    const err = await transport(older)
      .post(op, body)
      .catch((e: unknown) => e);
    expect(err).toBeInstanceOf(NotAppliedError);
    expect((err as NotAppliedError).fields).toEqual(["labels"]);
    const applied = { ...older, labels_applied: 1 };
    expect(await transport(applied).post(op, body)).toEqual(applied);
    expect(await transport(older).post(op, { entries: [entry] })).toEqual(older);
  });

  it.each([
    ["memory.import", { value: "a" }, { totals: { written: 2 }, results: [] }, { derived_from_run: "run-1" }],
    ["memory.import", { value: "a" }, { totals: { written: 2 }, results: [] }, { derived_from_complete: true }],
    ["memory.import", { value: "a" }, { totals: { written: 2 }, results: [] }, { derived_from: ["memory:c/k"] }],
    ["memory.bulk_set", { memory_key: "a", value: "a" }, { written: [] }, { derived_from_run: "run-1" }],
    ["memory.bulk_set", { memory_key: "a", value: "a" }, { written: [] }, { derived_from_complete: true }],
    ["memory.bulk_set", { memory_key: "a", value: "a" }, { written: [] }, { derived_from: ["memory:c/k"] }],
    ["knowledge.bulk_add", { source_uri: "a", content: "a" }, { written: [] }, { derived_from_run: "run-1" }],
    ["knowledge.bulk_add", { source_uri: "a", content: "a" }, { written: [] }, { derived_from_complete: true }],
  ])("a bulk entry that declares no labels is proven by labels_applied: %s %j", async (op, entry, older, sent) => {
    const body = { entries: [{ ...entry, ...sent }] };
    const err = await transport(older)
      .post(op, body)
      .catch((e: unknown) => e);
    expect(err).toBeInstanceOf(NotAppliedError);
    expect((err as NotAppliedError).fields).toEqual(Object.keys(sent));
    const applied = { ...older, labels_applied: 0 };
    expect(await transport(applied).post(op, body)).toEqual(applied);
  });

  it("an answer that names a sent field throws even with its proof", async () => {
    const err = await transport({ ...N_UPSERT, ...N1_UPSERT })
      .post("knowledge.upsert", { expected_revision: 6 })
      .catch((e: unknown) => e);
    expect(err).toBeInstanceOf(OlderReplicaError);
  });

  it.each([
    ["knowledge.upsert", { expected_revision: 6 }, { ...N_UPSERT, outcome: null }],
    ["knowledge.bulk_add", { entries: [GUARDED_ENTRY] }, { ...N_BULK, outcomes: null }],
  ])("an answer whose proof is null throws: %s %j", async (op, body, answer) => {
    const err = await transport(answer)
      .post(op, body)
      .catch((e: unknown) => e);
    expect(err).toBeInstanceOf(OlderReplicaError);
  });

  it.each([
    ["knowledge.upsert", { source_uri: "a" }, { ...N1_UPSERT, ignored_args: [] }],
    ["knowledge.upsert", { source_uri: "a", expected_revision: null }, N1_UPSERT],
    ["knowledge.bulk_add", { entries: [{ content: "y", source_uri: "b" }] }, N1_BULK],
    ["knowledge.bulk_add", { entries: [{ ...GUARDED_ENTRY, expected_revision: null }] }, N1_BULK],
    // An op the table does not list is never checked.
    ["knowledge.restore", { source_uri: "a", expected_revision: 3 }, { restored: true }],
  ])("an unguarded call on an older replica passes: %s %j", async (op, body, answer) => {
    expect(await transport(answer).post(op, body)).toEqual(answer);
  });

  it.each([
    ["knowledge.upsert", { source_uri: "a", expected_revision: 6 }, N_UPSERT],
    ["knowledge.upsert", { source_uri: "a", expected_revision: 0 }, N_UPSERT],
    ["knowledge.bulk_add", { entries: [GUARDED_ENTRY] }, N_BULK],
  ])("an answer that applied the field passes: %s %j", async (op, body, answer) => {
    expect(await transport(answer).post(op, body)).toEqual(answer);
  });

  const WITHHELD = { reason: "derived_from_mirror", message: "Kept for you alone.", kept_in: null, ways_forward: [] };
  it.each([
    ["memory.set", { memory_key: "k", value: "v", per_item_outcome: "kept" }, { version: 1, withheld: WITHHELD }],
    [
      "memory.bulk_set",
      { per_item_outcome: "labelled", entries: [{ memory_key: "k", value: "v" }] },
      { written: [{ memory_key: "k", withheld: WITHHELD }] },
    ],
  ])("a per-item outcome a server served is not named, applied or not: %s", async (op, body, answer) => {
    expect(await transport(answer).post(op, body)).toEqual(answer);
    const served = { ...answer, applied: [{ field: "per_item_outcome", requested: "kept", served: "labelled" }] };
    expect(await transport(served).post(op, body)).toEqual(served);
  });

  it.each([
    ["memory.set", { memory_key: "k", value: "v", per_item_outcome: "kept" }, { version: 1 }],
    ["memory.bulk_set", { per_item_outcome: "kept", entries: [{ memory_key: "k", value: "v" }] }, { written: [] }],
  ])("a per-item outcome an older server ignored throws with the write stored: %s", async (op, body, older) => {
    const err = await transport({ ...older, ignored_args: ["per_item_outcome"] })
      .post(op, body)
      .catch((e: unknown) => e);
    expect(err).toBeInstanceOf(NotAppliedError);
    expect(err).not.toBeInstanceOf(OlderReplicaError);
    const raised = err as NotAppliedError;
    expect([raised.fields, raised.stored]).toEqual([["per_item_outcome"], true]);
    expect(await transport(older).post(op, body)).toEqual(older);
  });

  it("a field without a proof is told by ignored_args alone, retryable on a read", () => {
    const spec = OP_BY_NAME["knowledge.list"] as { appliedFields?: Record<string, string> };
    const kept = spec.appliedFields;
    spec.appliedFields = { delimiter: "", lines: "" };
    try {
      const body = { delimiter: "/", lines: { start: 1, end: 2 } };
      let err: unknown;
      try {
        checkApplied("knowledge.list", body, result({ ignored_args: ["lines", "delimiter"] }));
      } catch (e) {
        err = e;
      }
      expect(err).toBeInstanceOf(NotAppliedError);
      expect(err).not.toBeInstanceOf(OlderReplicaError);
      const raised = err as NotAppliedError;
      expect([raised.fields, raised.stored, raised.code]).toEqual([["delimiter", "lines"], false, "NOT_APPLIED"]);
      expect([raised.category, raised.retryable]).toEqual(["dependency", true]);
      expect(raised.message).toBe(
        "knowledge.list: this server does not support delimiter, lines; it answered without them",
      );
      expect(() => checkApplied("knowledge.list", body, result({ ignored_args: [] }))).not.toThrow();
    } finally {
      spec.appliedFields = kept;
    }
  });

  it("a person filter an older server ignored throws; the applied page and an unsent field pass", async () => {
    const sent = { person_email: "ada@example.com" };
    const err = await transport({ rows: [], ignored_args: ["person_email"] })
      .post("erasure.list", sent)
      .catch((e: unknown) => e);
    expect(err).toBeInstanceOf(NotAppliedError);
    expect(err).not.toBeInstanceOf(OlderReplicaError);
    const raised = err as NotAppliedError;
    expect([raised.fields, raised.stored, raised.retryable, raised.status]).toEqual([
      ["person_email"],
      false,
      true,
      200,
    ]);
    expect(raised.message).toBe("erasure.list: this server does not support person_email; it answered without it");
    expect(await transport({ rows: [] }).post("erasure.list", sent)).toEqual({ rows: [] });
    const unsent = { rows: [], ignored_args: ["person_email"] };
    expect(await transport(unsent).post("erasure.list", { status: "done" })).toEqual(unsent);
  });

  it("an audience header the answer does not echo throws, for an op whose row names audience", async () => {
    const spec = OP_BY_NAME["memory.search"] as { appliedFields?: Record<string, string> };
    const kept = spec.appliedFields;
    spec.appliedFields = { audience: "audience" };
    try {
      const header = { "x-loom-AUDIENCE": "group:g1" };
      const err = await transport({ results: [] }, header)
        .post("memory.search", { query: "q" })
        .catch((e: unknown) => e);
      expect(err).toBeInstanceOf(NotAppliedError);
      expect([(err as NotAppliedError).fields, (err as NotAppliedError).stored]).toEqual([["audience"], false]);
      const echoed = { results: [], audience: ["group:g1"] };
      expect(await transport(echoed, header).post("memory.search", { query: "q" })).toEqual(echoed);
      expect(await transport({ results: [] }).post("memory.search", { query: "q" })).toEqual({ results: [] });
    } finally {
      spec.appliedFields = kept;
    }
  });

  it("notApplied keeps the sent order", () => {
    expect(notApplied({ ignored_args: ["b", "z", "a"] }, ["a", "b", "c"])).toEqual(["a", "b"]);
    expect(notApplied({}, ["a"])).toEqual([]);
  });

  it("sentFields reads values and entries", () => {
    const checked = { expected_revision: "outcome", "entries[].expected_revision": "outcomes" };
    expect(sentFields(checked, { expected_revision: 0 })).toEqual(["expected_revision"]);
    expect(sentFields(checked, { entries: [{}, { expected_revision: 2 }] })).toEqual(["entries[].expected_revision"]);
    expect(sentFields(checked, { expected_revision: null, entries: [{ x: 1 }] })).toEqual([]);
  });
});

describe("an answer audience", () => {
  // What a build before audiences answers a search that names one: the field named, no echo.
  const N1 = { results: [], ignored_args: ["audience"] };
  const N = { results: [], audience: "group:g" };

  // A client whose every request is answered with `answer`; the audience header of each.
  function client(answer: unknown, audience?: string) {
    const sent: Array<string | undefined> = [];
    const fetch = async (_url: string, init: RequestInit) => {
      sent.push((init.headers as Record<string, string>)["X-Loom-Audience"]);
      return new Response(JSON.stringify(answer), { status: 200 });
    };
    const c = new LoomClient({ baseUrl: "http://loom.test", apiKey: "k", fetch, retry: { maxAttempts: 1 }, audience });
    return { c, sent };
  }

  afterEach(() => vi.unstubAllEnvs());

  it("is sent on every call, and a content answer without its echo throws", async () => {
    vi.stubEnv("LOOM_AUDIENCE", "");
    const echoed = client(N, " group:g ");
    expect(await echoed.c.callRaw("search.query", { query: "q" })).toEqual(N);
    await echoed.c.callRaw("ops.capabilities", {});
    expect(echoed.sent).toEqual(["group:g", "group:g"]);
    const bare = client({ results: [] }, "group:g");
    await bare.c.callRaw("ops.capabilities", {});
    const err = await bare.c.callRaw("search.query", { query: "q" }).catch((e: unknown) => e);
    expect(err).toBeInstanceOf(NotAppliedError);
    expect([(err as NotAppliedError).fields, (err as NotAppliedError).stored]).toEqual([["audience"], false]);
  });

  it.each(["field", "header"])("one an older server ignored, sent in the %s, throws; the echo returns", async (by) => {
    vi.stubEnv("LOOM_AUDIENCE", "");
    const audience = by === "header" ? "group:g" : undefined;
    const body = by === "field" ? { query: "q", audience: "group:g" } : { query: "q" };
    const err = await client(N1, audience)
      .c.callRaw("search.query", body)
      .catch((e: unknown) => e);
    expect(err).toBeInstanceOf(NotAppliedError);
    expect([(err as NotAppliedError).fields, (err as NotAppliedError).code]).toEqual([["audience"], "NOT_APPLIED"]);
    expect(await client(N, audience).c.callRaw("search.query", body)).toEqual(N);
  });

  it("is sent to no route outside the op registry, which answers no content", async () => {
    vi.stubEnv("LOOM_AUDIENCE", "");
    const { c, sent } = client({ rows: [] }, "group:g");
    await c.transport.get("me/service_accounts");
    await c.transport.postBytes("knowledge.upload", { namespace: "docs" }, new Uint8Array([1]));
    expect(sent).toEqual([undefined, undefined]);
  });

  it("is sent to MCP in no header, and named for a tool call's argument", async () => {
    vi.stubEnv("LOOM_AUDIENCE", "");
    const { c, sent } = client({}, "group:g");
    await c.transport.request("POST", "/mcp", { json: {} });
    expect(sent).toEqual([undefined]);
    expect(c.transport.audience).toBe("group:g");
    const viaHeaders = new Transport({ baseUrl: "http://loom.test", headers: { "x-loom-audience": " everyone " } });
    expect([viaHeaders.audience, client({}, "").c.transport.audience]).toEqual(["everyone", ""]);
  });

  it("is sent with a stream or a request to the assistant's chat alone, never to the evidence pack", async () => {
    vi.stubEnv("LOOM_AUDIENCE", "");
    const { c, sent } = client({}, "group:g");
    await c.transport.stream("/v1/compliance/pack", { org: "acme" });
    await c.transport.stream(ASSISTANT_ROUTE, {});
    await c.transport.request("POST", ASSISTANT_ROUTE, { json: {} });
    expect(sent).toEqual([undefined, "group:g", "group:g"]);
  });

  it("leaves a caller's own audience header off the evidence pack's stream, and sends it to the chat", async () => {
    const sent: Array<string | null> = [];
    const fetch = async (_url: string, init: RequestInit) => {
      sent.push(new Headers(init.headers).get("X-Loom-Audience"));
      return new Response("{}", { status: 200 });
    };
    const t = new Transport({ baseUrl: "http://loom.test", apiKey: "k", fetch, retry: { maxAttempts: 1 } });
    await t.stream("/v1/compliance/pack", { org: "acme" }, { headers: { "x-loom-audience": "group:g" } });
    await t.stream(ASSISTANT_ROUTE, {}, { headers: { "X-LOOM-AUDIENCE": "group:g" } });
    expect(sent).toEqual([null, "group:g"]);
  });

  it("defaults to LOOM_AUDIENCE, which the option overrides", async () => {
    vi.stubEnv("LOOM_AUDIENCE", "everyone");
    const env = client({ ...N, audience: "everyone" });
    await env.c.callRaw("search.query", { query: "q" });
    const given = client(N, "group:g");
    await given.c.callRaw("search.query", { query: "q" });
    const none = client({ results: [] }, "");
    await none.c.callRaw("search.query", { query: "q" });
    expect([env.sent, given.sent, none.sent]).toEqual([["everyone"], ["group:g"], [undefined]]);
  });

  it.each(["group:a\nb", "group:\u00e9"])("an audience that is no header text is refused when built", (audience) => {
    expect(() => new Transport({ baseUrl: "http://loom.test", apiKey: "k", audience })).toThrow(
      /audience \(or LOOM_AUDIENCE\) must be printable ASCII/,
    );
  });
});
