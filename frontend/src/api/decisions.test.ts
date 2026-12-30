import { afterEach, describe, expect, it, vi } from "vitest";
import { ApiError } from "../lib/errors";
import { readDecision, readDecisionForReview } from "./decisions";

const SCOPE = { org: "acme", namespace: "team" };
const DECISION = {
  memory_key: "decision:redis",
  scenario: "Session cache",
  outcome: "Drop the Redis session cache",
  reasoning: "One cache is enough",
  decision_maker: "",
  made_at: "2026-12-01T10:00:00Z",
};
// memory.chain's answer for a key with no row the caller can read, and the answers of a
// replica that does not serve the op: a bare 404 of an older build, and `UNKNOWN_OP`.
const MISSING = () => Response.json({ detail: { code: "NOT_FOUND", message: "no live row" } }, { status: 404 });
const NOT_SERVED = () => Response.json({ detail: "Not Found" }, { status: 404 });
const UNKNOWN_OP = () =>
  Response.json({ detail: { code: "UNKNOWN_OP", message: "no such operation" } }, { status: 404 });

/** `answers` in turn, and the op and body of each call, without the `consumer` every
 *  dashboard call names. */
function wire(...answers: Array<() => Response>) {
  const fetchMock = vi.fn(async (_url: string, _init?: RequestInit) => {
    const next = answers.shift();
    if (!next) throw new Error("no answer left");
    return next();
  });
  vi.stubGlobal("fetch", fetchMock);
  return () =>
    fetchMock.mock.calls.map(([url, init]) => {
      const { consumer: _every, ...body } = JSON.parse(String(init?.body));
      return [url.split("/v1/")[1], body];
    });
}

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("readDecisionForReview", () => {
  const target = { ...SCOPE, memoryId: "m1", memoryKey: DECISION.memory_key, contentSha256: "c".repeat(64) };
  const editable = {
    found: true,
    memory_type: "decision",
    namespace: target.namespace,
    memory_id: target.memoryId,
    memory_key: target.memoryKey,
    content_sha256: target.contentSha256,
    version_text: "1152921504606846977",
    review_record_version: "a".repeat(64),
    access: "per_item",
    review_actions: ["correct"],
    owner: "Ana",
    review_text: { outcome: DECISION.outcome, reasoning: DECISION.reasoning, alternatives: ["Keep both"] },
  };
  it("reads the private record and its people by the reviewed ID", async () => {
    const sent = wire(() => Response.json(editable));
    expect(await readDecisionForReview(target)).toMatchObject({
      ...editable.review_text,
      owner: "Ana",
      version_text: editable.version_text,
      review_record_version: editable.review_record_version,
    });
    expect(sent()).toEqual([["memory.get_by_id", { org: "acme", memory_id: "m1", include_review_text: true }]]);
  });
  it.each([
    { found: false },
    { memory_id: "other" },
    { namespace: "elsewhere" },
    { memory_key: "other" },
    { memory_type: "semantic" },
    { content_sha256: "" },
    { content_sha256: "b".repeat(64) },
    { version_text: undefined },
    { version_text: "" },
    { version_text: "1e19" },
    { review_record_version: "1e19" },
    { review_record_version: "1152921504606846992" },
    { review_record_version: undefined },
    { review_record_version: 1152921504606847000 },
    { version_text: 1152921504606847000 },
    { review_text: undefined },
    { review_actions: ["confirm"] },
  ])("keeps the editor closed for a changed or unavailable decision %j", async (change) => {
    const sent = wire(() => Response.json({ ...editable, ...change }));
    expect(await readDecisionForReview(target)).toBeNull();
    expect(sent()).toHaveLength(1);
  });
});

describe("readDecision", () => {
  // Fails when the read goes to another op or another depth, or reads the record from
  // anywhere but the chain's seed.
  it("posts memory.chain with depth 1 and reads seed_decision", async () => {
    const sent = wire(() => Response.json({ seed: "decision:redis", seed_decision: DECISION, nodes: [], edges: [] }));
    expect(await readDecision(SCOPE, "decision:redis")).toEqual(DECISION);
    expect(sent()).toEqual([["memory.chain", { ...SCOPE, memory_key: "decision:redis", direction: "why", depth: 1 }]]);
  });

  it("a key that holds no decision gives null", async () => {
    wire(() => Response.json({ seed: "fact:a", seed_decision: null, nodes: [], edges: [] }));
    expect(await readDecision(SCOPE, "fact:a")).toBeNull();
  });

  // An unreadable key answers as a missing one: neither is an error.
  it("a 404 gives null", async () => {
    const sent = wire(MISSING);
    expect(await readDecision(SCOPE, "decision:hidden")).toBeNull();
    expect(sent()).toHaveLength(1);
  });

  // A replica that does not serve the op answers a bare 404 or `UNKNOWN_OP`: a second send
  // may reach one of this release.
  it.each([
    ["a bare 404", NOT_SERVED],
    ["`UNKNOWN_OP`", UNKNOWN_OP],
  ])("an op the replica does not serve (%s) is sent once more", async (_name, absent) => {
    const sent = wire(absent, () =>
      Response.json({ seed: "decision:redis", seed_decision: DECISION, nodes: [], edges: [] }),
    );
    expect(await readDecision(SCOPE, "decision:redis")).toEqual(DECISION);
    expect(sent()).toHaveLength(2);
  });

  // The second send reaches this release for a key with no served row: a missing decision.
  it("a bare 404 then NOT_FOUND gives null", async () => {
    const sent = wire(NOT_SERVED, MISSING);
    expect(await readDecision(SCOPE, "decision:gone")).toBeNull();
    expect(sent()).toHaveLength(2);
  });

  // The read is sent again only after the answer of a replica that does not serve the op:
  // any other coded refusal is the server's.
  it("a 404 with another code is an error, sent once", async () => {
    const sent = wire(() => Response.json({ detail: { code: "ORG_NOT_FOUND", message: "no org" } }, { status: 404 }));
    await expect(readDecision(SCOPE, "decision:redis")).rejects.toBeInstanceOf(ApiError);
    expect(sent()).toHaveLength(1);
  });

  it("an op no replica serves twice is an error, not a missing decision", async () => {
    const sent = wire(NOT_SERVED, NOT_SERVED);
    await expect(readDecision(SCOPE, "decision:redis")).rejects.toBeInstanceOf(ApiError);
    expect(sent()).toHaveLength(2);
  });
});
