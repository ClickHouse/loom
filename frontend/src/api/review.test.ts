import { afterEach, describe, expect, it, vi } from "vitest";
import {
  collapseMemoryDuplicates,
  consolidateMemories,
  decideProposals,
  listMemoryDuplicates,
  listProposals,
} from "./review";

afterEach(() => {
  vi.unstubAllGlobals();
});

const scope = { org: "acme", namespace: "team" };

// The tab's copy names what each call reads, so the call must send it.
describe("review requests", () => {
  it("sends the read sizes the tab's copy quotes", async () => {
    const fetchMock = vi.fn(async (_url: string, _init?: RequestInit) => Response.json({}));
    vi.stubGlobal("fetch", fetchMock);
    await consolidateMemories(scope, "claude-code");
    await collapseMemoryDuplicates(scope, true);
    await listMemoryDuplicates(scope);
    await listProposals(scope);
    const sent = new Map(
      fetchMock.mock.calls.map(([url, init]) => [url.split("/v1/")[1], JSON.parse(String(init?.body))]),
    );
    expect(sent.get("memory.consolidate")).toMatchObject({
      ...scope,
      agent: "claude-code",
      limit: 200,
      min_age_seconds: 3600,
    });
    expect(sent.get("memory.dedup_collapse")).toMatchObject({ ...scope, dry_run: true, limit: 5000 });
    expect(sent.get("memory.dedup_list")).toMatchObject({ ...scope, limit: 50 });
    expect(sent.get("memory.proposals")).toMatchObject({ ...scope, limit: 100 });
  });

  /** The bodies posted while `calls` runs, in order, without the `consumer` every call names. */
  async function bodies(calls: () => Promise<unknown>): Promise<Record<string, unknown>[]> {
    const fetchMock = vi.fn(async (_url: string, _init?: RequestInit) => Response.json({}));
    vi.stubGlobal("fetch", fetchMock);
    await calls();
    return fetchMock.mock.calls.map(([, init]) => {
      const { consumer: _every, ...body } = JSON.parse(String(init?.body));
      return body;
    });
  }

  it("a keyed read sends the keys", async () => {
    const [keyed, whole] = await bodies(async () => {
      await listProposals(scope, { keys: ["deploy_window"] });
      await listProposals(scope);
    });
    expect(keyed).toEqual({ ...scope, limit: 100, memory_keys: ["deploy_window"] });
    expect(whole).toEqual({ ...scope, limit: 100 });
  });

  it("the oldest order is sent, and the newest is the request with no order", async () => {
    // Fails when the default list sends a field a server a release behind would name as ignored.
    const [oldest, newest] = await bodies(async () => {
      await listProposals(scope, { order: "oldest" });
      await listProposals(scope, { order: "newest" });
    });
    expect(oldest).toEqual({ ...scope, limit: 100, order: "oldest" });
    expect(newest).toEqual({ ...scope, limit: 100 });
  });

  it("a rejection sends the hash it read and the reason", async () => {
    const hash = { deploy_window: "a".repeat(64) };
    const [rejected, bare, accepted] = await bodies(async () => {
      await decideProposals(scope, ["deploy_window"], "reject", hash, "Out of date");
      await decideProposals(scope, ["deploy_window"], "reject");
      await decideProposals(scope, ["deploy_window"], "accept", hash, "never sent");
    });
    const decision = { ...scope, memory_keys: ["deploy_window"] };
    expect(rejected).toEqual({ ...decision, decision: "reject", approved_sha256: hash, reason: "Out of date" });
    expect(bare).toEqual({ ...decision, decision: "reject" });
    expect(accepted).toEqual({ ...decision, decision: "accept", approved_sha256: hash });
  });
});
