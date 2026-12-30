import { afterEach, describe, expect, it, vi } from "vitest";
import { repositoryText } from "../test/opNames";
import { listDecisionEntries } from "./reviewQueue";
import { KINDS_PER_READ, readReviewWork, REVIEW_KINDS, reviewBadge, settles } from "./reviewWork";

afterEach(() => vi.unstubAllGlobals());

type Named = { kind: string } & Record<string, unknown>;
interface Body {
  kinds?: Named[];
  not_listed?: Named[];
  unknown_kinds?: string[];
  degraded?: string[];
}

/** Answers each worklist call as the server does: with the part of `body` about the kinds
 *  that call names. */
function answer(body: Body) {
  const fetchMock = vi.fn(async (_url: string, init: RequestInit) => {
    const named = new Set<string>(JSON.parse(String(init.body)).kinds);
    const part: Body = {
      degraded: body.degraded,
      kinds: body.kinds?.filter((k) => named.has(k.kind)),
      not_listed: body.not_listed?.filter((k) => named.has(k.kind)),
      unknown_kinds: body.unknown_kinds?.filter((k) => named.has(k)),
    };
    return new Response(JSON.stringify(part), { status: 200 });
  });
  vi.stubGlobal("fetch", fetchMock);
  return fetchMock;
}

/** The body of each call `fetchMock` was given. */
const sent = (fetchMock: ReturnType<typeof answer>) =>
  fetchMock.mock.calls.map(([, init]) => JSON.parse(String(init.body)));

/** How many kinds one namespace.worklist call may name, from the server's wire model; this
 *  build's bound in a checkout without the server. */
async function serverKindsBound(): Promise<number> {
  const models = await repositoryText("server", "identity/api/models_worklist.py");
  if (models === null) return KINDS_PER_READ;
  const bound = /^\s+kinds: .*Field\(default=None, max_length=(\d+)\)$/m.exec(models)?.[1];
  if (bound === undefined) throw new Error("no bound on `kinds` in NamespaceWorklistInput");
  return Number(bound);
}

describe("listDecisionEntries", () => {
  it("reports the missing identity check on a worklist with no owners", async () => {
    answer({
      kinds: [{ kind: "decision_owner_inactive", total: 0 }],
      degraded: ["decision_people: person_unread (TimeoutError)"],
    });
    const result = await listDecisionEntries({ org: "acme", namespace: "eng" });
    expect(result.unavailable).toBe(true);
  });

  it("reports a partial owner check even when the worklist returned zero", async () => {
    answer({
      kinds: [{ kind: "decision_owner_unadmitted", total: 0 }],
      degraded: ["decision_people: owners_unjudged (TimeoutError)"],
    });
    const result = await listDecisionEntries({ org: "acme", namespace: "eng" });
    expect(result.unavailable).toBe(true);
  });

  it.each([
    ["decision_owner_unadmitted", "unavailable", true],
    ["decision_orphaned", "role", false],
    ["proposal", "unavailable", false],
  ] as const)("distinguishes %s hidden by %s from a failed check", async (kind, cause, unavailable) => {
    const entry = { kind: "decision_owner_inactive", label: "Dana Lee" };
    vi.stubGlobal(
      "fetch",
      vi.fn(
        async () =>
          new Response(
            JSON.stringify({
              entries: [entry],
              kinds: [{ kind: entry.kind, total: 1 }],
              not_listed: [{ kind, cause }],
            }),
          ),
      ),
    );
    const result = await listDecisionEntries({ org: "acme", namespace: "eng" });
    expect(result.entries).toEqual([entry]);
    expect(result.more).toBe(0);
    expect(!!result.unavailable).toBe(unavailable);
  });
});

describe("readReviewWork", () => {
  it("limits a missing identity check to counts that depend on participation", async () => {
    const affected = ["discussion_decision", "decision_owner_inactive", "decision_owner_unadmitted"];
    const kinds = [...affected, "decision_orphaned", "conflict"];
    answer({
      kinds: kinds.map((kind) => ({ kind, total: 0 })),
      degraded: ["decision_people: person_unread (TimeoutError)"],
    });
    const work = await readReviewWork({ org: "acme", namespace: "eng" }, {}, kinds);
    expect(work.unknown).toEqual(affected);
    expect(Object.keys(work.counts)).toEqual(["decision_orphaned", "conflict"]);
  });

  it.each([
    ["decision_owner_unadmitted", "decision_people: owners_unjudged (TimeoutError)"],
    ["discussion_decision", "decision_trust: reviewers_unread"],
  ])("keeps an incomplete %s count unknown without dropping other counts", async (kind, failure) => {
    const kinds = [kind, "decision_owner_inactive", "conflict"];
    answer({ kinds: kinds.map((kind) => ({ kind, total: 0 })), degraded: [failure] });
    const work = await readReviewWork({ org: "acme", namespace: "eng" }, {}, kinds);
    expect(work.unknown).toEqual([kind]);
    expect(Object.keys(work.counts)).toEqual(kinds.slice(1));
  });

  it.each(["conflict", "names_replaced"])(
    "retains the %s count when a sibling request fails without a role change",
    async (kind) => {
      vi.stubGlobal(
        "fetch",
        vi.fn(async (_url: string, init: RequestInit) => {
          const part = JSON.parse(String(init.body)).kinds as string[];
          if (part.includes(kind)) return new Response(JSON.stringify({ kinds: [{ kind, total: 7 }] }));
          return new Response(JSON.stringify({ detail: { message: "Read failed" } }), { status: 502 });
        }),
      );
      await expect(readReviewWork({ org: "acme", namespace: "team" })).rejects.toMatchObject({
        partial: {
          counts: { [kind]: { n: 7 } },
          hidden: [],
          unknown: expect.arrayContaining([kind === "conflict" ? "names_replaced" : "conflict"]),
        },
        cause: { status: 502 },
      });
    },
  );
  it.each(["duplicate", "names_replaced"])(
    "retains a role restriction for %s when another worklist call fails",
    async (kind) => {
      vi.stubGlobal(
        "fetch",
        vi.fn(async (_url: string, init: RequestInit) => {
          const kinds = JSON.parse(String(init.body)).kinds as string[];
          if (kinds.includes(kind))
            return new Response(
              JSON.stringify({
                not_listed: [
                  { kind, cause: "role" },
                  { kind: "report", cause: "unavailable" },
                ],
              }),
            );
          return new Response(JSON.stringify({ detail: { message: "Read failed" } }), { status: 502 });
        }),
      );
      await expect(readReviewWork({ org: "acme", namespace: "team" })).rejects.toMatchObject({
        partial: { hidden: [kind] },
        cause: { status: 502 },
      });
    },
  );
  it("refuses immediately when another worklist call is still pending", async () => {
    const refused = new Response(JSON.stringify({ detail: { message: "Read failed" } }), { status: 403 });
    vi.stubGlobal(
      "fetch",
      vi
        .fn()
        .mockReturnValueOnce(new Promise(() => {}))
        .mockResolvedValueOnce(refused),
    );
    await expect(readReviewWork({ org: "acme", namespace: "team" })).rejects.toMatchObject({ status: 403 });
  });

  it.each([
    [502, 403],
    [401, 502],
    [502, 401],
    [403, 502],
    [502, 503],
  ])("preserves an access refusal when the parallel worklist calls return %i and %i", async (first, second) => {
    const fail = (status: number) => new Response(JSON.stringify({ detail: { message: "Read failed" } }), { status });
    const calls = vi.fn().mockResolvedValueOnce(fail(first)).mockResolvedValueOnce(fail(second));
    vi.stubGlobal("fetch", calls);
    const expected = second === 401 || second === 403 ? second : first;
    await expect(readReviewWork({ org: "acme", namespace: "team" })).rejects.toMatchObject({ status: expected });
    expect(calls).toHaveBeenCalledTimes(Math.ceil(REVIEW_KINDS.length / KINDS_PER_READ));
  });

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
    for (const body of sent(fetchMock))
      expect(body).toMatchObject({ org: "acme", namespace: "team", count_only: true });
    expect(sent(fetchMock).flatMap((b) => b.kinds)).toEqual(REVIEW_KINDS);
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
    expect(sent(fetchMock).flatMap((b) => b.kinds)).toContain("channel_pending_notice");
    expect(reviewBadge(work, "admin")).toBe(3);
    expect(reviewBadge(work, "writer")).toBe(1);
  });

  // Fails if the read stops asking for the answer reports, an admin's badge leaves them out,
  // or a role the server does not show them takes them as none waiting.
  it("counts the answer reports into an admin's badge, and leaves them hidden below admin", async () => {
    const fetchMock = answer({
      kinds: [
        { kind: "report", total: 1, settle_role: "admin" },
        { kind: "answer_report", total: 2, settle_role: "admin" },
      ],
    });
    const work = await readReviewWork({ org: "acme", namespace: "team" });
    expect(sent(fetchMock).flatMap((b) => b.kinds)).toContain("answer_report");
    expect(work.counts.answer_report).toEqual({ n: 2, capped: false, settleRole: "admin" });
    expect(reviewBadge(work, "admin")).toBe(3);
    expect(reviewBadge(work, "writer")).toBe(0);
    answer({ not_listed: [{ kind: "answer_report", cause: "role" }] });
    expect((await readReviewWork({ org: "acme", namespace: "team" })).hidden).toEqual(["answer_report"]);
  });

  // Fails if the badge leaves out the memories agents ask to change, which a writer decides.
  it("counted for a writer: the changes agents ask for", async () => {
    const fetchMock = answer({ kinds: [{ kind: "change_request", total: 2, settle_role: "writer" }] });
    const work = await readReviewWork({ org: "acme", namespace: "team" });
    expect(sent(fetchMock).flatMap((b) => b.kinds)).toContain("change_request");
    expect(reviewBadge(work, "writer")).toBe(2);
    expect(reviewBadge(work, "viewer")).toBe(0);
  });

  // Fails if a call names more kinds than the server takes: it refuses the whole call, and
  // the badge and every tab count go with it. A replica a release behind holds the bound too.
  it("names no more kinds in one call than the server takes, and merges the calls' answers", async () => {
    const bound = await serverKindsBound();
    expect(KINDS_PER_READ).toBeLessThanOrEqual(bound);
    const fetchMock = answer({
      kinds: [
        { kind: "conflict", total: 1, settle_role: "admin" },
        { kind: "correction", total: 2, settle_role: "writer" },
      ],
      not_listed: [{ kind: "stale_term", cause: "role" }],
      unknown_kinds: ["question"],
    });
    const work = await readReviewWork({ org: "acme", namespace: "team" }, { fresh: true });
    const bodies = sent(fetchMock);
    expect(bodies.length).toBeGreaterThan(1);
    for (const body of bodies) {
      expect(body.kinds.length).toBeLessThanOrEqual(bound);
      expect(body.fresh).toBe(true);
    }
    expect(bodies.flatMap((b) => b.kinds)).toEqual(REVIEW_KINDS);
    expect(work).toEqual({
      counts: {
        conflict: { n: 1, capped: false, settleRole: "admin" },
        correction: { n: 2, capped: false, settleRole: "writer" },
      },
      hidden: ["stale_term"],
      unknown: ["question"],
    });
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

  // Fails if a settling role of "none", which is the rank of a token with no role and no
  // role an op asks for, is read as one every role reaches.
  it("counts a kind settled by `none` for nobody", () => {
    const odd = { counts: { odd: { n: 4, capped: false, settleRole: "none" } }, hidden: [], unknown: [] };
    for (const role of ["admin", "writer", "viewer", "none", null] as const) {
      expect(reviewBadge(odd, role), String(role)).toBe(0);
      expect(settles(role, "none"), String(role)).toBe(false);
    }
    expect(settles("admin", "admin")).toBe(true);
  });

  // Fails if a departed owner of open decisions is left out of the count read, or counted
  // apart from the worklist's order.
  it("counts a departed owner's decisions after the decisions that wait, each once", () => {
    const at = REVIEW_KINDS.indexOf("discussion_decision");
    expect(REVIEW_KINDS[at + 1]).toBe("decision_owner_inactive");
    expect(new Set(REVIEW_KINDS).size).toBe(REVIEW_KINDS.length);
    const decisions = {
      counts: {
        discussion_decision: { n: 1, capped: false, settleRole: "writer" },
        decision_owner_inactive: { n: 1, capped: false, settleRole: "writer" },
      },
      hidden: [],
      unknown: [],
    };
    expect(reviewBadge(decisions, "writer")).toBe(2);
    expect(reviewBadge(decisions, "viewer")).toBe(0);
  });

  // Fails if a collection's orphaned decisions are left out of the count read, or counted
  // by their number rather than as the collection's one entry, or for a role that cannot
  // delete them.
  it("counts a collection's orphaned decisions once, for an admin", () => {
    const at = REVIEW_KINDS.indexOf("decision_owner_inactive");
    expect(REVIEW_KINDS[at + 1]).toBe("decision_orphaned");
    const orphaned = {
      counts: { decision_orphaned: { n: 1, capped: false, settleRole: "admin" } },
      hidden: [],
      unknown: [],
    };
    expect(reviewBadge(orphaned, "admin")).toBe(1);
    expect(reviewBadge(orphaned, "writer")).toBe(0);
  });

  // Fails if the private decisions whose owner can no longer read them are left out of the
  // count read, or counted by their number rather than as the collection's one entry.
  it("counts the private decisions whose owner lost access once, for a writer", () => {
    const at = REVIEW_KINDS.indexOf("decision_orphaned");
    expect(REVIEW_KINDS[at + 1]).toBe("decision_owner_unadmitted");
    const unadmitted = {
      counts: { decision_owner_unadmitted: { n: 1, capped: false, settleRole: "writer" } },
      hidden: [],
      unknown: [],
    };
    expect(reviewBadge(unadmitted, "writer")).toBe(1);
    expect(reviewBadge(unadmitted, "viewer")).toBe(0);
  });
});
