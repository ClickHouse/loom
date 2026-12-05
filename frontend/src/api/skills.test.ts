import { afterEach, describe, expect, it, vi } from "vitest";
import { listSkills } from "./skills";

// The list read's request: the page draws its rows under the header's namespace, so the
// read names that namespace alone.

function stubFetch(status: number, body: string) {
  const fetchMock = vi.fn(async (_url: string, _init?: RequestInit) => new Response(body, { status }));
  vi.stubGlobal("fetch", fetchMock);
  return fetchMock;
}

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("listSkills", () => {
  it("reads the namespace shown alone, for the kind and the search asked", async () => {
    const row = { namespace: "", name: "loom", kind: "builtin", description: "What Loom can do for a task." };
    const fetchMock = stubFetch(200, JSON.stringify({ skills: [row], total: 1, next_cursor: "" }));
    const found = await listSkills({ org: "acme", namespace: "team" }, { kind: "builtin", query: "loom" });
    expect(found).toEqual({ skills: [row], total: 1, next_cursor: "" });
    const [url, init] = fetchMock.mock.calls[0];
    expect(String(url)).toMatch(/\/v1\/skill\.list$/);
    // "this", not the op's default: a skill of another namespace would be listed under
    // this one, on a row that opens the not-found state.
    expect(JSON.parse(String(init?.body))).toMatchObject({
      org: "acme",
      namespace: "team",
      namespace_scope: "this",
      kind: "builtin",
      query: "loom",
    });
  });

  it("asks for every kind and no search by default", async () => {
    const fetchMock = stubFetch(200, JSON.stringify({ skills: [], total: 0, next_cursor: "" }));
    await listSkills({ org: "acme", namespace: "team" });
    expect(JSON.parse(String(fetchMock.mock.calls[0][1]?.body))).toMatchObject({
      namespace_scope: "this",
      kind: "all",
      query: "",
    });
  });
});
