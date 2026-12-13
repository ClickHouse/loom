import { afterEach, describe, expect, it, vi } from "vitest";
import { compareRevisions, getRevisionRuns, getRunReliance, listRunsPage, RUN_LIST_MAX_Q } from "./runs";

// run.list takes a search of at most RUN_LIST_MAX_Q characters: a longer one (a pasted
// goal) is cut to it, so the page shows results rather than a 422.

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("listRunsPage", () => {
  it("cuts a search longer than run.list takes", async () => {
    const fetchMock = vi.fn(async (_url: string, _init?: RequestInit) => Response.json({ runs: [], total: 0 }));
    vi.stubGlobal("fetch", fetchMock);
    await listRunsPage({ org: "dev", namespace: "team" }, { q: `  ${"x".repeat(RUN_LIST_MAX_Q + 50)}  ` });
    const body = JSON.parse(String(fetchMock.mock.calls[0][1]?.body)) as { q: string };
    expect(body.q).toHaveLength(RUN_LIST_MAX_Q);
  });

  it("cuts by characters, never inside one", async () => {
    const fetchMock = vi.fn(async (_url: string, _init?: RequestInit) => Response.json({ runs: [], total: 0 }));
    vi.stubGlobal("fetch", fetchMock);
    await listRunsPage({ org: "dev", namespace: "team" }, { q: "😀".repeat(RUN_LIST_MAX_Q + 50) });
    const body = JSON.parse(String(fetchMock.mock.calls[0][1]?.body)) as { q: string };
    expect(Array.from(body.q)).toHaveLength(RUN_LIST_MAX_Q);
    expect(body.q).not.toMatch(/[\uD800-\uDBFF](?![\uDC00-\uDFFF])/);
  });

  // A full later page has no total and still pages; a server that ignores `offset` does not.
  it("tells a full later page from a server that does not page", async () => {
    const answer = (out: object) =>
      vi.stubGlobal(
        "fetch",
        vi.fn(async () => Response.json(out)),
      );
    const id = { org: "dev", namespace: "team" };
    answer({ runs: [] });
    expect(await listRunsPage(id, { offset: 50 })).toMatchObject({ total: null, paged: true });
    answer({ runs: [], ignored_args: ["offset", "order_by"] });
    expect(await listRunsPage(id, { offset: 50 })).toMatchObject({ total: null, paged: false });
    answer({ runs: [] });
    expect(await listRunsPage(id, {})).toMatchObject({ total: null, paged: false });
    answer({ runs: [], total: 0 });
    expect(await listRunsPage(id, {})).toMatchObject({ total: 0, paged: true });
  });
});

describe("getRunReliance", () => {
  it("asks for the run in the namespace the page reads", async () => {
    const answer = { found: true, items: [], truncated: false };
    const fetchMock = vi.fn(async (_url: string, _init?: RequestInit) => Response.json(answer));
    vi.stubGlobal("fetch", fetchMock);
    expect(await getRunReliance({ org: "dev", namespace: "team" }, "r-1", [])).toEqual(answer);
    expect(String(fetchMock.mock.calls[0][0])).toMatch(/\/v1\/run\.reliance$/);
    const sent: unknown = JSON.parse(String(fetchMock.mock.calls[0][1]?.body));
    expect(sent).toMatchObject({ org: "dev", namespace: "team", run_id: "r-1" });
    // A read that names no other namespace sends no list: a server a release behind names nothing ignored.
    expect(sent).not.toHaveProperty("namespaces");
  });

  it("names the other namespaces whose reads of the run are listed", async () => {
    const fetchMock = vi.fn(async (_url: string, _init?: RequestInit) =>
      Response.json({ found: true, items: [], truncated: false }),
    );
    vi.stubGlobal("fetch", fetchMock);
    await getRunReliance({ org: "dev", namespace: "team" }, "r-1", ["platform", "research"]);
    expect(JSON.parse(String(fetchMock.mock.calls[0][1]?.body))).toMatchObject({
      namespace: "team",
      run_id: "r-1",
      namespaces: ["platform", "research"],
    });
  });
});

describe("getRevisionRuns", () => {
  // Fails when the read names the item, its window or the run namespaces under another
  // field than the server reads, or asks another operation.
  it("posts the item, the window and the run namespaces", async () => {
    const answer = { found: false, kind: "document", key: "docs://runbook", revisions: [], statement: "" };
    const fetchMock = vi.fn(async (_url: string, _init?: RequestInit) => Response.json(answer));
    vi.stubGlobal("fetch", fetchMock);
    const got = await getRevisionRuns(
      { org: "dev", namespace: "kb" },
      { kind: "document", key: "docs://runbook", since: "2026-11-10T00:00:00.000Z", runNamespaces: ["team"] },
    );
    expect(got).toEqual(answer);
    expect(String(fetchMock.mock.calls[0][0])).toMatch(/\/v1\/run\.revision_runs$/);
    // `consumer` is what every dashboard request carries.
    expect(JSON.parse(String(fetchMock.mock.calls[0][1]?.body))).toEqual({
      consumer: "loom-ui",
      org: "dev",
      namespace: "kb",
      kind: "document",
      key: "docs://runbook",
      since: "2026-11-10T00:00:00.000Z",
      run_namespaces: ["team"],
    });
  });
});

describe("compareRevisions", () => {
  // Fails when a version leaves as a JSON number, which rounds a memory's, or the task set,
  // the run namespaces or the window go under another field than the server reads.
  it("posts the two versions as text, the task set, the run namespaces and the window", async () => {
    const answer = { found: false, kind: "memory", key: "deploy_window", missing: ["baseline"], statement: "" };
    const fetchMock = vi.fn(async (_url: string, _init?: RequestInit) => Response.json(answer));
    vi.stubGlobal("fetch", fetchMock);
    const got = await compareRevisions(
      { org: "dev", namespace: "team" },
      {
        kind: "memory",
        key: "deploy_window",
        baseline: "1796308329123456789",
        compared: "1796308329123456790",
        taskSet: { agent: [], environment: [], model: ["m-large"], consumer: [""] },
        runNamespaces: ["platform"],
        since: "2026-11-10T00:00:00Z",
        until: "2026-12-10T00:00:00Z",
      },
    );
    expect(got).toEqual(answer);
    expect(String(fetchMock.mock.calls[0][0])).toMatch(/\/v1\/run\.compare_revisions$/);
    const sent = String(fetchMock.mock.calls[0][1]?.body);
    expect(sent).toContain('"baseline":"1796308329123456789"');
    expect(sent).toContain('"compared":"1796308329123456790"');
    // The top-level `consumer` is what every dashboard request carries; the task set's is a filter.
    expect(JSON.parse(sent)).toEqual({
      consumer: "loom-ui",
      org: "dev",
      namespace: "team",
      kind: "memory",
      key: "deploy_window",
      baseline: "1796308329123456789",
      compared: "1796308329123456790",
      task_set: { agent: [], environment: [], model: ["m-large"], consumer: [""] },
      run_namespaces: ["platform"],
      since: "2026-11-10T00:00:00Z",
      until: "2026-12-10T00:00:00Z",
    });
  });
});
