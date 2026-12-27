/**
 * The TypeScript framework stores and `Session` against a running Loom: each reads back its own
 * rows as reads the client makes on its own. At each `automaticPerItem` setting every read a
 * store makes of its rows carries `X-Loom-Read: automatic` and the setting as
 * `include_per_item`, which the server reads (no answer names it in `ignored_args`); no write
 * carries either; and the store reads back what it wrote, which holds no per-item content, so
 * every setting serves it. The Python stores run the same cases in
 * tests/integration/test_framework_stores_per_item.py. The OpenAI Agents session appends
 * through `memory.append_batch`, which only the Postgres memory authority serves; its reads
 * are checked over the wire in src/store-own-scope-reads.test.ts.
 *
 * Run with a Loom you started and a token that administers the namespace (a session turns
 * conversation recording on): `LOOM_BASE_URL=... LOOM_API_KEY=... npm run test:integ -- test/integ/store-per-item.test.ts`.
 *
 * The kept saves run from the Python file, which signs a person in, reads a mirrored copy
 * whose list leaves out another reader of the namespace, and passes the person's token
 * (`LOOM_KEPT_TOKEN`), the namespace (`LOOM_KEPT_NAMESPACE`) and the user Loom keeps the
 * person's saves under (`LOOM_KEPT_USER`): a save the server keeps for the person comes back
 * at `"own"` and `true`, not at `false`, and warns at `false` alone.
 */
import { randomUUID } from "node:crypto";
import { describe, expect, it, vi } from "vitest";
import { Agent } from "../../src/agent.js";
import { LoomStore } from "../../src/integrations/langgraph.js";
import { LoomMemoryStorage } from "../../src/integrations/mastra-memory.js";
import { LoomMemoryStore } from "../../src/integrations/strands.js";
import { type AutomaticPerItem, KEPT_WRITE_WARNING } from "../../src/per-item.js";

const baseUrl = process.env.LOOM_BASE_URL ?? "";
const apiKey = process.env.LOOM_API_KEY ?? "";
const org = process.env.LOOM_ORG ?? "dev";
const namespace = process.env.LOOM_NAMESPACE ?? "store-per-item-test";
const keptToken = process.env.LOOM_KEPT_TOKEN ?? "";
const keptNamespace = process.env.LOOM_KEPT_NAMESPACE ?? "";
const keptUser = process.env.LOOM_KEPT_USER ?? "";

const SETTINGS: AutomaticPerItem[] = ["own", false, true];

// One op request: its op, its read mark, the include_per_item it sent ("-" for none) and the
// answer's ignored_args.
type Sent = { op: string; read: string | null; perItem: unknown; ignored: string[] };

/** An Agent at `setting` whose op requests are recorded in `sent` as each answer arrives. */
function recorded(name: string, setting: AutomaticPerItem) {
  const sent: Sent[] = [];
  const fetch = async (url: string, init: RequestInit) => {
    const response = await globalThis.fetch(url, init);
    const op = new URL(url).pathname.split("/v1/").pop() ?? "";
    if (init.method === "POST" && /^[a-z_]+(\.[a-z_]+)+$/.test(op)) {
      const body = JSON.parse(String(init.body)) as Record<string, unknown>;
      const answer = response.ok ? ((await response.clone().json()) as { ignored_args?: string[] }) : {};
      sent.push({
        op,
        read: new Headers(init.headers).get("X-Loom-Read"),
        perItem: body.include_per_item ?? "-",
        ignored: answer.ignored_args ?? [],
      });
    }
    return response;
  };
  const agent = new Agent(org, namespace, name, {
    baseUrl,
    apiKey,
    consumer: "ts-sdk-integ",
    automaticPerItem: setting,
    fetch,
  });
  return { agent, sent };
}

/**
 * Each op of `reads` was sent, and each request of one carried the mark and `setting`, which
 * the server read; no other request carried either.
 */
function expectMarked(sent: Sent[], setting: AutomaticPerItem, reads: string[]) {
  expect(sent.map((s) => s.op)).toEqual(expect.arrayContaining(reads));
  for (const s of sent) {
    if (reads.includes(s.op)) {
      expect([s.op, s.read, s.perItem]).toEqual([s.op, "automatic", setting]);
      expect(s.ignored).not.toContain("include_per_item");
    } else {
      expect([s.op, s.read, s.perItem]).toEqual([s.op, null, "-"]);
    }
  }
}

describe.skipIf(!baseUrl || !apiKey)("framework stores read back their own rows on live Loom", () => {
  it.for(SETTINGS)("the LangGraph.js store reads back its items (%s)", async (setting) => {
    const { agent, sent } = recorded("store-per-item-langgraph", setting);
    const store = new LoomStore(agent);
    const ns = [`lgjs-${randomUUID()}`, "alice"];
    await store.put(ns, "prefs", { seat: "aisle", meal: "vegetarian" });
    expect((await store.get(ns, "prefs"))?.value).toEqual({ seat: "aisle", meal: "vegetarian" });
    expect((await store.search(ns)).map((i) => i.key)).toEqual(["prefs"]);
    expect(await store.listNamespaces({ prefix: ns })).toEqual([ns]);
    // A write is ranked once its search document lands.
    await expect
      .poll(async () => (await store.search(ns, { query: "aisle seat vegetarian meal" })).map((i) => i.key), {
        timeout: 15_000,
      })
      .toEqual(["prefs"]);
    expectMarked(sent, setting, ["memory.get", "memory.list", "memory.bulk_get", "memory.search"]);
  });

  it.for(SETTINGS)("the Strands store finds what it added (%s)", async (setting) => {
    const { agent, sent } = recorded("store-per-item-strands", setting);
    // The case's own tag, which the store writes and searches under.
    const store = new LoomMemoryStore(agent, { honourAbstain: false, tags: [`case:${randomUUID()}`] });
    const fact = `Alice prefers aisle seats on the ${randomUUID().slice(0, 8)} flight`;
    await store.add(fact);
    await expect
      .poll(async () => (await store.search("Alice aisle seats flight")).map((e) => e.content), { timeout: 15_000 })
      .toContain(fact);
    expectMarked(sent, setting, ["memory.search"]);
  });

  it.for(SETTINGS)("the Mastra storage reads back its threads (%s)", async (setting) => {
    const { agent, sent } = recorded("store-per-item-mastra", setting);
    const resourceId = `mastra-${randomUUID()}`;
    const storage = new LoomMemoryStorage(agent, { resourceId, storeId: "per-item" });
    const createdAt = new Date("2025-01-01T00:00:00Z");
    const thread = { id: "t1", resourceId, title: "First", createdAt, updatedAt: createdAt, metadata: {} };
    try {
      await storage.saveThread({ thread });
      expect((await storage.getThreadById({ threadId: "t1" }))?.title).toBe("First");
      const listed = await storage.listThreads({ filter: { resourceId } });
      expect(listed.threads.map((t) => t.id)).toEqual(["t1"]);
    } finally {
      await storage.dangerouslyClearAll();
    }
    expectMarked(sent, setting, ["memory.get", "memory.list"]);
  });

  it.for(SETTINGS)("a session reads back its transcript and resumes (%s)", async (setting) => {
    const { agent, sent } = recorded("store-per-item-session", setting);
    // Recording conversations is a namespace admin's switch.
    await agent.call("conversation.set_logging", { enabled: true });
    const session = agent.session(`thread-${randomUUID()}`, { userId: "alice", flushEvery: 0 });
    await session.append({ role: "user", content: "I prefer aisle seats" });
    expect(session.transcriptStored).toBe(true);
    await expect
      .poll(async () => (await session.history()).map((m) => [m.role, m.content]), { timeout: 15_000 })
      .toEqual([["user", "I prefer aisle seats"]]);
    const resumed = await session.resume();
    expect(resumed.messages.map((m) => [m.role, m.content])).toEqual([["user", "I prefer aisle seats"]]);
    expectMarked(sent, setting, ["context.pack", "conversation.get"]);
  });
});

describe.skipIf(!baseUrl || !keptToken || !keptNamespace || !keptUser)(
  "a store's save kept for its person on live Loom",
  () => {
    const agent = (name: string, setting: AutomaticPerItem) =>
      new Agent(org, keptNamespace, name, {
        baseUrl,
        apiKey: keptToken,
        consumer: "ts-sdk-integ",
        automaticPerItem: setting,
      });

    /** The kept-write warnings `save` emits. */
    async function keptWarnings(save: () => Promise<unknown>): Promise<unknown[]> {
      const emit = vi.spyOn(process, "emitWarning");
      try {
        await save();
        return emit.mock.calls.filter(([, options]) => (options as { type?: string })?.type === KEPT_WRITE_WARNING);
      } finally {
        emit.mockRestore();
      }
    }

    it("the LangGraph.js store reads a kept put back at own and true, not at false", async () => {
      const store = (setting: AutomaticPerItem) => new LoomStore(agent("langgraph", setting));
      const ns = ["trips", `ts-${randomUUID().slice(0, 8)}`];
      // Kept for the person under the person's user, read under none: at "own" the store reads
      // its kept saves back under any user, so it warns of none.
      expect(await keptWarnings(() => store("own").put(ns, "kept-plan", { note: "partner discount" }))).toEqual([]);
      const back: boolean[] = [];
      for (const setting of SETTINGS) back.push((await store(setting).get(ns, "kept-plan")) !== null);
      expect(back).toEqual([true, false, true]);
      // No read at false serves a kept row, so a put at false warns of it.
      const put = () => store(false).put(ns, "kept-false", { note: "partner discount" });
      expect(await keptWarnings(put)).toHaveLength(1);
    });

    it("the Mastra storage reads a thread kept under its resource back at own and true, not at false", async () => {
      // It reads only its resource's rows, so its resource is the user the save is kept under.
      const storage = (setting: AutomaticPerItem) =>
        new LoomMemoryStorage(agent("mastra", setting), { resourceId: keptUser, storeId: "kept" });
      const createdAt = new Date("2025-01-01T00:00:00Z");
      const threadId = `kept-${randomUUID().slice(0, 8)}`;
      const thread = {
        id: threadId,
        resourceId: keptUser,
        title: "Plan",
        createdAt,
        updatedAt: createdAt,
        metadata: {},
      };
      expect(await keptWarnings(() => storage("own").saveThread({ thread }))).toEqual([]);
      const back: boolean[] = [];
      for (const setting of SETTINGS) back.push((await storage(setting).getThreadById({ threadId })) !== null);
      expect(back).toEqual([true, false, true]);
      // Kept under its resource, a thread saved at false is still not read back, so it warns.
      const later = { ...thread, id: `${threadId}-false` };
      expect(await keptWarnings(() => storage(false).saveThread({ thread: later }))).toHaveLength(1);
    });
  },
);
