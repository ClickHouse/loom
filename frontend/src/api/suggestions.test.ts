import { afterEach, describe, expect, it, vi } from "vitest";
import { countSuggestions } from "./suggestionCount";
import { decideSuggestions, listSuggestions } from "./suggestions";

afterEach(() => vi.unstubAllGlobals());

function answer(body: object, status = 200) {
  const fetchMock = vi.fn(async () => new Response(JSON.stringify(body), { status }));
  vi.stubGlobal("fetch", fetchMock);
  return fetchMock;
}
const sent = (fetchMock: ReturnType<typeof answer>) => {
  const [path, init] = fetchMock.mock.calls[0] as unknown as [string, RequestInit];
  return { path, body: JSON.parse(String(init.body)) };
};
const SCOPE = { org: "acme", namespace: "team" };

describe("listSuggestions", () => {
  // Fails if a page drops the filter or the page size, sends an empty cursor that a server
  // would read as a position, or a read after a decision is not fresh.
  it("sends the filter and the page size, and the cursor and fresh only when set", async () => {
    const fetchMock = answer({ suggestions: [], next_cursor: "" });
    await listSuggestions(SCOPE, { mine: true, limit: 50 });
    const first = sent(fetchMock);
    expect(first.path).toBe("/v1/memory.suggestions");
    expect(first.body).toMatchObject({ org: "acme", namespace: "team", mine: true, limit: 50 });
    expect(first.body).not.toHaveProperty("cursor");
    expect(first.body).not.toHaveProperty("fresh");
    fetchMock.mockClear();
    await listSuggestions(SCOPE, { mine: false, limit: 50, cursor: "c-2", fresh: true });
    expect(sent(fetchMock).body).toMatchObject({ mine: false, limit: 50, cursor: "c-2", fresh: true });
  });
});

describe("decideSuggestions", () => {
  // Fails if an accept is not bound to the hash each suggestion was read at, which the
  // server needs to accept it.
  it("sends each id with the hash it was read at", async () => {
    const fetchMock = answer({ results: [{ id: "a1", decided: true, code: "" }] });
    const results = await decideSuggestions(
      SCOPE,
      [
        { id: "a1", content_sha256: "h1" },
        { id: "b2", content_sha256: "h2" },
      ],
      "accept",
    );
    const { path, body } = sent(fetchMock);
    expect(path).toBe("/v1/memory.suggestion_decide");
    expect(body).toMatchObject({
      org: "acme",
      namespace: "team",
      ids: ["a1", "b2"],
      decision: "accept",
      approved_sha256: { a1: "h1", b2: "h2" },
    });
    expect(body).not.toHaveProperty("user_id");
    expect(results).toEqual([{ id: "a1", decided: true, code: "" }]);
  });
});

describe("countSuggestions", () => {
  // Fails if the count reads a page, a count after a decision is not fresh, or a server a
  // release behind, which has no such op, counts as a failure: it makes no suggestions.
  it("asks for the count alone, and reads 0 from a server that does not serve it", async () => {
    let fetchMock = answer({ total: 7, suggestions: [] });
    expect(await countSuggestions(SCOPE)).toBe(7);
    expect(sent(fetchMock).body).toMatchObject({ org: "acme", namespace: "team", count_only: true });
    expect(sent(fetchMock).body).not.toHaveProperty("fresh");
    fetchMock = answer({ total: 6 });
    expect(await countSuggestions(SCOPE, true)).toBe(6);
    expect(sent(fetchMock).body).toMatchObject({ count_only: true, fresh: true });
    answer({ detail: { code: "UNKNOWN_OP", message: "unknown operation" } }, 404);
    expect(await countSuggestions(SCOPE)).toBe(0);
    answer({ detail: { code: "INTERNAL", message: "boom" } }, 500);
    await expect(countSuggestions(SCOPE)).rejects.toThrow();
  });
});
