import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { declareAppliesTo, NotADefinition } from "./definitions";

// What a definition applies to is written into its stored value: read with memory.get, the
// `applies_to` key replaced, and written back with memory.set under the hash the claim was
// read with, so the server refuses a definition edited in between.

const ID = { org: "acme", namespace: "team" };
const CLAIM = { memory_key: "definition/active-user", content_sha256: "a".repeat(64) };
const STORED = {
  found: true,
  value: {
    term: "Active user",
    body: "Signed in during the last 30 days.",
    applies_to: { team: "Growth", region: "EU" },
  },
  memory_type: "definition",
  tags: ["metrics"],
  char_limit: 4000,
  content_sha256: "c".repeat(64),
};

/** Answers memory.get with `stored` and memory.set with a new version; returns the calls as
 *  [op, body], each body without the client's own `consumer` label. */
function serve(stored: Record<string, unknown>) {
  const calls: Array<[string, Record<string, unknown>]> = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string, init: RequestInit) => {
      const op = String(url).split("/v1/")[1];
      const { consumer: _, ...body } = JSON.parse(String(init.body));
      calls.push([op, body]);
      return new Response(JSON.stringify(op === "memory.get" ? stored : { version: 2, pinned: false }), {
        status: 200,
        headers: { "content-type": "application/json" },
      });
    }),
  );
  return calls;
}

beforeEach(() => vi.unstubAllGlobals());
afterEach(() => vi.unstubAllGlobals());

describe("declareAppliesTo", () => {
  it("replaces applies_to in the stored value and writes it back under the claim's hash", async () => {
    const calls = serve(STORED);
    await declareAppliesTo(ID, CLAIM, { team: "Finance", product: "" });
    expect(calls.map(([op]) => op)).toEqual(["memory.get", "memory.set"]);
    // The namespace-wide row: agent `-`, and no user or session.
    expect(calls[0][1]).toEqual({ ...ID, agent: "-", memory_key: CLAIM.memory_key });
    expect(calls[1][1]).toEqual({
      ...ID,
      agent: "-",
      memory_key: CLAIM.memory_key,
      // The other fields stay; the scope is the one declared, with no key left from before.
      value: { term: "Active user", body: "Signed in during the last 30 days.", applies_to: { team: "Finance" } },
      memory_type: "definition",
      tags: ["metrics"],
      char_limit: 4000,
      // The claim's hash, not the one the read just answered.
      if_match_sha256: CLAIM.content_sha256,
    });
  });

  it("removes applies_to when neither name is given", async () => {
    const calls = serve(STORED);
    await declareAppliesTo(ID, CLAIM, { team: "", product: "" });
    expect(calls[1][1].value).toEqual({ term: "Active user", body: "Signed in during the last 30 days." });
  });

  it.each([
    ["a text", { ...STORED, value: "Active user: signed in." }],
    ["a list", { ...STORED, value: ["Active user"] }],
    ["gone", { found: false, value: null, memory_type: null }],
  ])("writes nothing when the stored value is %s", async (_, stored) => {
    const calls = serve(stored);
    await expect(declareAppliesTo(ID, CLAIM, { team: "Finance" })).rejects.toBeInstanceOf(NotADefinition);
    expect(calls.map(([op]) => op)).toEqual(["memory.get"]);
  });
});
