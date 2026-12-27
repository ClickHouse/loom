import { afterEach, describe, expect, it, vi } from "vitest";
import { restoredTag, snapshotNamespace } from "./maintenance";

// What the snapshot download sends, and what of the answer it keeps out of the saved file.

function stubFetch(body: unknown) {
  const fetchMock = vi.fn(async (_url: string, _init?: RequestInit) => new Response(JSON.stringify(body)));
  vi.stubGlobal("fetch", fetchMock);
  return fetchMock;
}

afterEach(() => vi.unstubAllGlobals());

describe("snapshotNamespace", () => {
  it("asks for no per-item rows and keeps the answer's counts out of the payload", async () => {
    const fetchMock = stubFetch({
      snapshot_id: "s1",
      memories: [],
      kept_left_out: 2,
      applied: [{ field: "include_per_item", requested: false, reason: "left_out", left_out: 3 }],
    });
    const out = await snapshotNamespace({ org: "acme", namespace: "team" });
    const [url, init] = fetchMock.mock.calls[0];
    expect(String(url)).toMatch(/\/v1\/namespace\.snapshot$/);
    expect(JSON.parse(String(init?.body))).toMatchObject({ org: "acme", namespace: "team", include_per_item: false });
    expect(out.payload).toEqual({ snapshot_id: "s1", memories: [] });
    expect(out.leftOut).toEqual({ admitted: 3, kept: 2 });
  });

  it("reads an answer with no count as an unknown number and no kept rows", async () => {
    stubFetch({ snapshot_id: "s1", memories: [] });
    const out = await snapshotNamespace({ org: "acme", namespace: "team" });
    expect(out.leftOut).toEqual({ admitted: null, kept: 0 });
  });
});

it("tags a restore's kept and labelled rows by its snapshot", () => {
  expect(restoredTag("s1")).toBe("restored:s1");
});
