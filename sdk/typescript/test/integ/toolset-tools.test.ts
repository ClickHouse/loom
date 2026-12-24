/**
 * `agent.tools(scope, { toolset })` against a running Loom (same environment as
 * live.test.ts): the definitions are the connection's `tools/list`, hashed with each number
 * as the server printed it, a call's text is the raw `tools/call` text at the same
 * `reply_chars` (the helper fills in the Agent's namespace, which a raw call names, but on
 * a search, which reads the caller's home and own namespaces; a live query's answer, and a
 * search's that found nothing, also names the request that made it), a write routed
 * through `loom_op` on `context` is refused with the toolset that serves it, and the
 * connection's `reply_chars` bounds a call that asks for more.
 */
import { createHash } from "node:crypto";
import { beforeAll, describe, expect, it } from "vitest";
import { canonicalJson } from "../../src/canonical-json.js";
import { Datapack, LoomClient, LoomError } from "../../src/index.js";
import { keepingNumbers } from "../../src/mcp-client.js";

const base = process.env.LOOM_BASE_URL ?? "";
const key = process.env.LOOM_API_KEY ?? "";
const org = process.env.LOOM_ORG ?? "dev";
const ns = process.env.LOOM_NAMESPACE ?? `ts-sdk-toolset-${Math.random().toString(16).slice(2, 8)}`;
const REPLY_CHARS = 20_000;
const DOC = "docs/runbook.md";
const LONG_DOC = "docs/ledger.md";
const LONG_TEXT = Array.from(
  { length: 4_000 },
  (_, n) => `Entry ${n + 1}: the café ledger notes shift ${n + 1} at the north gate.\n`,
)
  .join("")
  .slice(0, 100_000);

/** One raw JSON-RPC request on `/mcp?<query>`: the answer's text and its `result`. */
async function raw(method: string, params: Record<string, unknown>, query: string) {
  const res = await fetch(`${base}/mcp?${query}`, {
    method: "POST",
    headers: {
      Authorization: `Bearer ${key}`,
      "Content-Type": "application/json",
      Accept: "application/json, text/event-stream",
      "Mcp-Session-Id": crypto.randomUUID().replaceAll("-", ""),
    },
    body: JSON.stringify({ jsonrpc: "2.0", id: 1, method, params }),
  });
  expect(res.status).toBe(200);
  const text = await res.text();
  return { text, result: JSON.parse(text).result as Record<string, unknown> };
}

async function rawText(name: string, args: Record<string, unknown>, query: string): Promise<string> {
  const { result } = await raw("tools/call", { name, arguments: args }, query);
  return (result.content as Array<{ type: string; text: string }>)
    .filter((c) => c.type === "text")
    .map((c) => c.text)
    .join("\n");
}

describe.skipIf(!base || !key)("toolset tools on live loom", () => {
  const client = new LoomClient({ baseUrl: base, apiKey: key, consumer: "ts-sdk-integ" });
  const bot = new Datapack(org, ns, client).agent("toolset-bot");

  beforeAll(async () => {
    await bot.call("knowledge.add", {
      source_uri: DOC,
      title: "Runbook",
      content: "The deploy window is Tuesday.",
    } as never);
    await bot.call("knowledge.add", { source_uri: LONG_DOC, title: "Ledger", content: LONG_TEXT } as never);
  });

  // The hash is taken over the listing the connection served, each number as printed; that
  // it equals the server's own hash is checked on the shared listing vectors.
  it("lists the connection's tools, and hashes the listing it was served", async () => {
    const { text } = await raw("tools/list", {}, "toolset=context");
    const listed = (JSON.parse(text).result as { tools: Array<Record<string, unknown>> }).tools;
    const exact = (keepingNumbers(text) as { result: { tools: Array<Record<string, unknown>> } }).result.tools;
    const tools = await bot.tools({}, { toolset: "context" }).load();
    try {
      expect(tools.definitions("anthropic").map((d) => [d.name, d.description, d.input_schema])).toEqual(
        listed.map((t) => [t.name, t.description, t.inputSchema]),
      );
      const rows = canonicalJson(exact.map((t) => [t.name, t.description, t.inputSchema]));
      expect(await tools.listingSha256()).toBe(createHash("sha256").update(rows, "utf8").digest("hex"));
    } finally {
      await tools.close();
    }
  });

  it("reads the raw tools/call text at the same reply_chars", async () => {
    const query = `toolset=context&reply_chars=${REPLY_CHARS}`;
    const tools = await bot.tools({}, { toolset: "context", replyChars: REPLY_CHARS }).load();
    try {
      for (const [name, args, sent] of [
        ["loom_fetch", { source_uri: DOC }, { source_uri: DOC, namespace: ns }],
        [
          "loom_op",
          { op: "knowledge.catalog", arguments: {} },
          { op: "knowledge.catalog", arguments: { namespace: ns } },
        ],
      ] as const) {
        expect(await tools.execute(name, structuredClone(args))).toBe(await rawText(name, sent, query));
      }
      // An operation no source of the namespace serves.
      const unserved = { calls: [{ op: `${ns}/runbook-db/deploys` }] };
      const requestId = /"request_id":\s*"[^"]*"/g;
      const got = await tools.execute("loom_query", structuredClone(unserved));
      const sent = await rawText("loom_query", { ...unserved, namespace: ns }, query);
      expect(got.replace(requestId, "")).toBe(sent.replace(requestId, ""));
      const searchId = /\nRequest id: \S+$/;
      const search = { query: "deploy window" };
      const searched = await tools.execute("loom_search", structuredClone(search));
      expect(searched.replace(searchId, "")).toBe((await rawText("loom_search", search, query)).replace(searchId, ""));
    } finally {
      await tools.close();
    }
  });

  it("returns the refusal of a write on context, and throws it with raiseErrors", async () => {
    const planted = { op: "memory.set", arguments: { memory_key: "planted", value: "x" } };
    const tools = await bot.tools({}, { toolset: "context" }).load();
    const raising = await bot.tools({}, { toolset: "context", raiseErrors: true }).load();
    try {
      expect(await tools.execute("loom_op", structuredClone(planted))).toContain("core+context");
      const err = await raising.execute("loom_op", structuredClone(planted)).catch((e: unknown) => e);
      expect(err).toBeInstanceOf(LoomError);
      expect((err as LoomError).code).toBe("UNKNOWN_OP");
    } finally {
      await tools.close();
      await raising.close();
    }
  });

  it("bounds a call that asks for more than the connection's reply_chars", async () => {
    const tools = await bot.tools({}, { toolset: "context", replyChars: REPLY_CHARS }).load();
    try {
      const text = await tools.execute("loom_fetch", { source_uri: LONG_DOC, reply_chars: 40_000 });
      expect(text.length).toBeLessThanOrEqual(REPLY_CHARS);
      const applied = JSON.parse(text).applied as Array<Record<string, unknown>>;
      expect(applied).toContainEqual(
        expect.objectContaining({ field: "reply_chars", requested: 40_000, served: REPLY_CHARS }),
      );
    } finally {
      await tools.close();
    }
  });
});
