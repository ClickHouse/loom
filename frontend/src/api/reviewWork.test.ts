import { afterEach, describe, expect, it, vi } from "vitest";
import { readReviewWork, REVIEW_KINDS, reviewBadge } from "./reviewWork";

afterEach(() => vi.unstubAllGlobals());

function answer(body: object) {
  const fetchMock = vi.fn(async () => new Response(JSON.stringify(body), { status: 200 }));
  vi.stubGlobal("fetch", fetchMock);
  return fetchMock;
}

describe("readReviewWork", () => {
  // Fails if the read lists rows, leaves a queue's kind out, counts conflicted rows where
  // the server counts conflicts or changed rows where it counts changed upstreams, or takes
  // a kind the role is not shown, or one a server a release behind does not know, as
  // nothing waiting.
  it("counts every kind once, by decision, and says which are not known", async () => {
    const fetchMock = answer({
      kinds: [
        { kind: "conflict", total: 6, groups_total: null, open_conflicts: 3, settle_role: "admin" },
        { kind: "upstream_changed", total: 5, groups_total: 2, open_conflicts: null, settle_role: "writer" },
        { kind: "document_draft", total: 2, capped: true, settle_role: "writer" },
      ],
      not_listed: [
        { kind: "report", cause: "role" },
        { kind: "discussion_decision", cause: "unavailable" },
      ],
      unknown_kinds: ["duplicate"],
    });
    const work = await readReviewWork({ org: "acme", namespace: "team" });
    const [, init] = fetchMock.mock.calls[0] as unknown as [string, RequestInit];
    expect(JSON.parse(String(init.body))).toMatchObject({
      org: "acme",
      namespace: "team",
      kinds: REVIEW_KINDS,
      count_only: true,
    });
    expect(work).toEqual({
      counts: {
        conflict: { n: 3, capped: false, settleRole: "admin" },
        upstream_changed: { n: 2, capped: false, settleRole: "writer" },
        document_draft: { n: 2, capped: true, settleRole: "writer" },
      },
      hidden: ["report"],
      unknown: ["discussion_decision", "duplicate"],
    });
  });

  // Fails if the read stops asking for the answer reports, or names more kinds than the
  // server takes in one read.
  it("counts the answer reports into an admin's badge", async () => {
    const fetchMock = answer({ kinds: [{ kind: "answer_report", total: 2, settle_role: "admin" }] });
    const work = await readReviewWork({ org: "acme", namespace: "team" });
    const [, init] = fetchMock.mock.calls[0] as unknown as [string, RequestInit];
    expect(JSON.parse(String(init.body)).kinds).toContain("answer_report");
    expect(REVIEW_KINDS.length).toBeLessThanOrEqual(32);
    expect(reviewBadge(work, "admin")).toBe(2);
    expect(reviewBadge(work, "writer")).toBe(0);
  });

  // Fails if the read stops asking for the Slack channels waiting for their notice, or an
  // admin's badge leaves them out.
  it("counts the channels waiting for their notice into an admin's badge", async () => {
    const fetchMock = answer({
      kinds: [
        { kind: "proposal", total: 1, settle_role: "writer" },
        { kind: "channel_pending_notice", total: 2, settle_role: "admin" },
      ],
    });
    const work = await readReviewWork({ org: "acme", namespace: "team" });
    const [, init] = fetchMock.mock.calls[0] as unknown as [string, RequestInit];
    expect(JSON.parse(String(init.body)).kinds).toContain("channel_pending_notice");
    expect(reviewBadge(work, "admin")).toBe(3);
    expect(reviewBadge(work, "writer")).toBe(1);
  });

  // Fails if a server a release behind, which sends no `open_conflicts`, counts no conflict.
  it("counts conflicted rows from a server that does not count conflicts", async () => {
    answer({ kinds: [{ kind: "conflict", total: 6, settle_role: "admin" }] });
    const work = await readReviewWork({ org: "acme", namespace: "team" });
    expect(work.counts.conflict).toEqual({ n: 6, capped: false, settleRole: "admin" });
  });
});

describe("reviewBadge", () => {
  const work = {
    counts: {
      conflict: { n: 3, capped: false, settleRole: "admin" },
      document_draft: { n: 2, capped: false, settleRole: "writer" },
      later: { n: 5, capped: false, settleRole: "steward" },
    },
    hidden: [],
    unknown: [],
  };
  // Fails if a role counts decisions it cannot make, or a settling role this build does not
  // know is counted for anyone.
  it("counts the decisions the role makes", () => {
    expect(reviewBadge(work, "admin")).toBe(5);
    expect(reviewBadge(work, "writer")).toBe(2);
    expect(reviewBadge(work, "viewer")).toBe(0);
    expect(reviewBadge(work, null)).toBe(0);
  });
});
