/**
 * The TypeScript memory recalls against a Loom holding rows drawn from a mirrored copy: A, which
 * another writer labelled for the copy's readers, the decision another writer's run drew from the
 * copy, and B, which the token's agent wrote after reading the copy, kept for its person. Each
 * recall sends its reads as reads the client makes on its own (`Agent.automaticRead`): every one
 * carries `X-Loom-Read: automatic` and the client's `automaticPerItem` as `include_per_item`, which
 * the server reads (no answer names it in `ignored_args`). At `"own"` a recall serves B and none of
 * the others, and no search answer is marked as one that read a mirror; at `false` it serves none;
 * at `true` every one, and an answer that serves another writer's row is marked; under the
 * collection's limits at `off`, B alone. A recall that names a memory type or a user reaches only
 * the rows stored under it. The LangGraph.js store, the OpenAI Agents session and the Mastra
 * storage read only the rows they wrote (store-per-item.test.ts, src/store-own-scope-reads.test.ts).
 *
 * tests/integration/test_sdk_per_item_recall.py builds the rows in its own process and runs this
 * file once per setting, on a new token of the agent, with the setting, the rows and the keys the
 * setting serves in `LOOM_RECALL`; it checks the write the token sends next and, under the limits,
 * the application's own search.
 */
import { describe, expect, it } from "vitest";
import { Agent } from "../../src/agent.js";
import { LoomMemoryService } from "../../src/integrations/google-adk.js";
import { LoomMemoryRetriever } from "../../src/integrations/langchain.js";
import { LoomMemoryStore } from "../../src/integrations/strands.js";
import type { AutomaticPerItem } from "../../src/per-item.js";

// A row: its key, its text, the memory type and user it is stored under, and whether the token's
// agent wrote it.
type Row = { key: string; text: string; memory_type: string; user_id: string; own: boolean };
// The setting, whether the collection's limits are at `off`, the keys the setting serves, the
// user whose rows a recall that names one reads, and the rows.
type World = { setting: AutomaticPerItem; clamped: boolean; served: string[]; user: string; rows: Row[] };

const baseUrl = process.env.LOOM_BASE_URL ?? "";
const apiKey = process.env.LOOM_API_KEY ?? "";
const org = process.env.LOOM_ORG ?? "";
const namespace = process.env.LOOM_NAMESPACE ?? "";
const world = process.env.LOOM_RECALL ? (JSON.parse(process.env.LOOM_RECALL) as World) : undefined;

// One request the client sent: its op, its read mark, the include_per_item it sent ("-" for none),
// and its answer's mirrored mark and ignored_args.
type Sent = { op: string; read: string | null; perItem: unknown; mirrored: boolean; ignored: string[] };

/** An Agent at `setting` whose op requests are recorded in `sent` as each answer arrives. */
function recorded(setting: AutomaticPerItem) {
  const sent: Sent[] = [];
  const fetch = async (url: string, init: RequestInit) => {
    const response = await globalThis.fetch(url, init);
    const op = new URL(url).pathname.split("/v1/").pop() ?? "";
    if (init.method === "POST" && /^[a-z_]+(\.[a-z_]+)+$/.test(op)) {
      const body = JSON.parse(String(init.body)) as Record<string, unknown>;
      const answer = response.ok
        ? ((await response.clone().json()) as { mirrored?: boolean; ignored_args?: string[] })
        : {};
      sent.push({
        op,
        read: new Headers(init.headers).get("X-Loom-Read"),
        perItem: body.include_per_item ?? "-",
        mirrored: answer.mirrored === true,
        ignored: answer.ignored_args ?? [],
      });
    }
    return response;
  };
  const agent = new Agent(org, namespace, "recaller", {
    baseUrl,
    apiKey,
    consumer: "ts-sdk-integ",
    automaticPerItem: setting,
    fetch,
  });
  return { agent, sent };
}

// A recall: the keys among `w.rows` it serves for one query, and the rows it can reach.
type Recall = {
  name: string;
  reaches: (row: Row, w: World) => boolean;
  keys: (agent: Agent, query: string, w: World) => Promise<string[]>;
};

const RECALLS: Recall[] = [
  {
    name: "LangChain's memory retriever",
    reaches: () => true,
    keys: async (agent, query) => {
      const docs = await new LoomMemoryRetriever(agent, { k: 10, honourAbstain: false }).invoke(query);
      return docs.map((d) => String(d.metadata.memory_key));
    },
  },
  {
    // Its searches are limited to its memory type, semantic by default.
    name: "the Strands store",
    reaches: (row) => row.memory_type === "semantic",
    keys: async (agent, query) => {
      const entries = await new LoomMemoryStore(agent, { maxSearchResults: 10, honourAbstain: false }).search(query);
      return entries.map((e) => String(e.metadata?.memory_key));
    },
  },
  {
    // It reads one user's memories, which name no key: a memory is known by its text.
    name: "Google ADK's memory service",
    reaches: (row, w) => row.user_id === w.user,
    keys: async (agent, query, w) => {
      const service = new LoomMemoryService(agent, { appName: "recall", topK: 10, honourAbstain: false });
      const { memories } = await service.searchMemory({ appName: "recall", userId: w.user, query });
      const keyOf = new Map(w.rows.map((r) => [r.text, r.key]));
      return memories.flatMap((m) => keyOf.get(m.content?.parts?.[0]?.text ?? "") ?? []);
    },
  },
];

describe.skipIf(!baseUrl || !apiKey || !world)("memory recalls over rows drawn from a mirrored copy", () => {
  const w = world as World;

  it.for(RECALLS)("$name serves the rows its setting admits", async (recall) => {
    const { agent, sent } = recorded(w.setting);
    const found = new Set<string>();
    for (const row of w.rows) {
      for (const key of await recall.keys(agent, row.text, w)) found.add(key);
    }
    const expected = w.rows.filter((r) => w.served.includes(r.key) && recall.reaches(r, w));
    const known = new Set(w.rows.map((r) => r.key));
    expect([...found].filter((k) => known.has(k)).sort()).toEqual(expected.map((r) => r.key).sort());

    const searches = sent.filter((s) => s.op === "memory.search");
    expect(searches.length).toBeGreaterThanOrEqual(w.rows.length);
    for (const s of sent) {
      expect([s.op, s.read, s.perItem]).toEqual([s.op, "automatic", w.setting]);
      expect(s.ignored).not.toContain("include_per_item");
    }
    // At "own" and false no search answer is marked; at true a recall that served another
    // writer's row was answered marked. Under the limits the mark is not checked.
    const mirrored = searches.some((s) => s.mirrored);
    if (!w.clamped && w.setting !== true) expect(mirrored).toBe(false);
    if (!w.clamped && w.setting === true && expected.some((r) => !r.own)) expect(mirrored).toBe(true);
  });
});
