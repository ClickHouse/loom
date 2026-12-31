import { afterEach, describe, expect, it, vi } from "vitest";
import {
  collapseMemoryDuplicates,
  consolidateApply,
  consolidateMemories,
  decideProposals,
  listMemoryDuplicates,
  listProposals,
  resolveMemoryDuplicate,
} from "./review";

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

const scope = { org: "acme", namespace: "team" };

// The tab's copy names what each call reads, so the call must send it.
describe("review requests", () => {
  it("checks the revision of the selected copy in every decision", async () => {
    const fetchMock = vi.fn(async (_url: string, _init?: RequestInit) => Response.json({}));
    vi.stubGlobal("fetch", fetchMock);
    const group = {
      canonical_id: "first",
      canonical_agent: "bot",
      canonical_key: "rule",
      dup_count: 2,
      bulk_revision: "group",
      duplicates: ["a", "b"].map((memory_id) => ({
        memory_id,
        memory_key: "rule",
        agent: memory_id,
        pair_revision: "revision-" + memory_id,
      })),
    };
    for (const decision of ["keep_canonical", "keep_duplicate", "keep_both"] as const) {
      await resolveMemoryDuplicate(scope, group, "b", decision);
    }
    expect(fetchMock.mock.calls.map(([, init]) => JSON.parse(String(init?.body)))).toEqual(
      ["keep_canonical", "keep_duplicate", "keep_both"].map((decision) => ({
        ...scope,
        consumer: "loom-ui",
        canonical_id: "first",
        confirm_canonical_key: "rule",
        duplicate_id: "b",
        decision,
        if_match_pair: "revision-b",
      })),
    );
  });

  it.each(["preview", "apply"])("does not retry a busy %s after the preview closes", async (step) => {
    vi.useFakeTimers();
    const fetchMock = vi.fn(async () =>
      Response.json(
        {
          detail: {
            code: "SERVER_BUSY",
            message: "Retry shortly",
            reason: "requests",
            retry_after_s: 2,
            criticality: "interactive",
          },
        },
        { status: 429 },
      ),
    );
    vi.stubGlobal("fetch", fetchMock);
    const controller = new AbortController();
    const opts = { signal: controller.signal };
    const call =
      step === "preview"
        ? consolidateMemories(scope, "claude-code", "", opts)
        : consolidateApply(scope, "claude-code", [], "", opts);
    const answer = call.catch((e: unknown) => e);
    await vi.advanceTimersByTimeAsync(1000);
    controller.abort();
    await vi.advanceTimersByTimeAsync(2000);
    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(await answer).toBe(controller.signal.reason);
  });

  it("sends the read sizes the tab's copy quotes", async () => {
    const fetchMock = vi.fn(async (_url: string, _init?: RequestInit) => Response.json({}));
    vi.stubGlobal("fetch", fetchMock);
    await consolidateMemories(scope, "claude-code", "");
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
      // The tab previews: the call that merges every cluster is not one it makes.
      dry_run: true,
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

  it("an apply sends the hash, the key, the text and the members without their text", async () => {
    const member = (key: string) => ({
      memory_key: key,
      memory_id: `id-${key}`,
      content_sha256: "c".repeat(64),
      value: `the text of ${key}`,
      value_truncated: false,
    });
    const cluster = {
      cluster_hash: "a".repeat(64),
      canonical_key: "home_city",
      canonical_value: "Lives in Lisbon.",
      merged_keys: ["city", "town"],
      cluster_size: 2,
      members: [member("city"), member("town")],
    };
    const [applied] = await bodies(() => consolidateApply(scope, "claude-code", [cluster], ""));
    expect(applied).toEqual({
      ...scope,
      agent: "claude-code",
      clusters: [
        {
          cluster_hash: "a".repeat(64),
          canonical_key: "home_city",
          canonical_value: "Lives in Lisbon.",
          members: ["city", "town"].map((key) => ({
            memory_key: key,
            memory_id: `id-${key}`,
            content_sha256: "c".repeat(64),
          })),
        },
      ],
    });
  });

  // Fails when a preview or a merge for a user reads or writes the memories of no user.
  it("a preview and an apply for a user send the user", async () => {
    const [preview, applied] = await bodies(async () => {
      await consolidateMemories(scope, "claude-code", "u-42");
      await consolidateApply(scope, "claude-code", [], "u-42");
    });
    expect(preview).toMatchObject({ ...scope, agent: "claude-code", user_id: "u-42", dry_run: true });
    expect(applied).toEqual({ ...scope, agent: "claude-code", user_id: "u-42", clusters: [] });
  });

  // Fails when the request for no user changes: the server reads an absent user as none.
  it("no user sends no user_id", async () => {
    const [preview] = await bodies(() => consolidateMemories(scope, "claude-code", ""));
    expect(preview).toEqual({ ...scope, agent: "claude-code", limit: 200, min_age_seconds: 3600, dry_run: true });
  });

  it("a keyed read sends the keys", async () => {
    const [keyed, whole] = await bodies(async () => {
      await listProposals(scope, { keys: ["deploy_window"] });
      await listProposals(scope);
    });
    expect(keyed).toEqual({ ...scope, include_per_item: true, limit: 100, memory_keys: ["deploy_window"] });
    expect(whole).toEqual({ ...scope, include_per_item: true, limit: 100 });
  });

  it("the oldest order is sent, and the newest is the request with no order", async () => {
    // Fails when the default list sends a field a server a release behind would name as ignored.
    const [oldest, newest] = await bodies(async () => {
      await listProposals(scope, { order: "oldest" });
      await listProposals(scope, { order: "newest" });
    });
    expect(oldest).toEqual({ ...scope, include_per_item: true, limit: 100, order: "oldest" });
    expect(newest).toEqual({ ...scope, include_per_item: true, limit: 100 });
  });

  it("the default list sends no cursor", async () => {
    // Fails when the first page sends a field a server a release behind would name as
    // ignored, or when a next page is asked without the cursor given.
    const [first, blank, next] = await bodies(async () => {
      await listProposals(scope);
      await listProposals(scope, { cursor: "" });
      await listProposals(scope, { order: "oldest", cursor: "c1" });
    });
    expect(first).toEqual({ ...scope, include_per_item: true, limit: 100 });
    expect(blank).toEqual({ ...scope, include_per_item: true, limit: 100 });
    expect(next).toEqual({ ...scope, include_per_item: true, limit: 100, order: "oldest", cursor: "c1" });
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
