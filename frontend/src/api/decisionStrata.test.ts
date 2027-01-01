import { afterEach, describe, expect, it, vi } from "vitest";
import { decisionLabel, type DecisionLabels, type LabelItem } from "./decisionStrata";
import { labelItem, labels } from "../test/decisionStrata";

// The labeller's client. These fail when `list` shows only its first page of held sets,
// when a claim that stopped short of its count before reading every set gives up or
// says nothing is left, or when a label drops the revisions it was read at.

afterEach(() => {
  vi.unstubAllGlobals();
});

const SCOPE = { org: "acme", namespace: "team" };

/** A server that answers each call with the next of `answers`, and the bodies it was sent. */
function serve(...answers: DecisionLabels[]): () => Record<string, unknown>[] {
  const fetchMock = vi.fn(async (_url: string, _init?: RequestInit) => Response.json(answers.shift()));
  vi.stubGlobal("fetch", fetchMock);
  return () =>
    fetchMock.mock.calls.map(([url, init]) => {
      expect(url.split("/v1/")[1]).toBe("knowledge.suites.decision_label");
      const { consumer: _every, ...body } = JSON.parse(String(init?.body));
      return body;
    });
}

const set = (id: string, linked = 0): LabelItem[] => [
  labelItem({ item_id: id, set_id: id }),
  ...Array.from({ length: linked }, (_, i) => labelItem({ item_id: `${id}-${i}`, set_id: id })),
];

describe("decisionLabel", () => {
  it("lists every page of the sets held, the largest page at a time", async () => {
    const sent = serve(
      labels(set("s-1", 1), { next_cursor: "s-1" }),
      labels(set("s-2"), { next_cursor: "s-2" }),
      labels(set("s-3")),
    );
    const got = await decisionLabel(SCOPE, "list", { itemKind: "labelling", taskId: "t-1" });
    expect(got.items.map((i) => i.item_id)).toEqual(["s-1", "s-1-0", "s-2", "s-3"]);
    expect(got.next_cursor).toBe("");
    expect(sent().map((b) => [b.limit, b.cursor])).toEqual([
      [50, ""],
      [50, "s-1"],
      [50, "s-2"],
    ]);
    expect(sent()[0]).toMatchObject({ org: "acme", namespace: "team", task_id: "t-1", item_kind: "labelling" });
  });

  it("claims on from where a claim stopped until it took the count of sets", async () => {
    const sent = serve(
      labels(set("s-1", 2), { next_cursor: "s-1" }),
      labels([], { next_cursor: "s-9" }),
      labels(set("s-10"), { next_cursor: "s-10" }),
    );
    const got = await decisionLabel(SCOPE, "claim", { itemKind: "labelling", count: 2 });
    expect(got.items.map((i) => i.set_id)).toEqual(["s-1", "s-1", "s-1", "s-10"]);
    expect(got.none_left).toBe(false);
    expect(sent().map((b) => [b.count, b.cursor])).toEqual([
      [2, ""],
      [1, "s-1"],
      [1, "s-9"],
    ]);
  });

  it("says nothing is left only when no claim took a set", async () => {
    serve(labels([], { next_cursor: "s-4" }), labels([], { none_left: true }));
    expect((await decisionLabel(SCOPE, "claim", { count: 3 })).none_left).toBe(true);
    serve(labels(set("s-1"), { next_cursor: "s-1" }), labels([], { none_left: true }));
    const took = await decisionLabel(SCOPE, "claim", { count: 3 });
    expect(took.items).toHaveLength(1);
    expect(took.none_left).toBe(false);
  });

  it("sends a label with the revisions it was read at and the version it replaces", async () => {
    const sent = serve(labels([labelItem()]));
    const decisions = [{ ref: "d1", support: [{ turn: 1, start: -1, end: -1 }], same_as: [] }];
    await decisionLabel(SCOPE, "label", {
      itemId: "i-1",
      decisions,
      revisions: { "i-1": 3, "i-2": 1 },
      ifVersion: 2,
    });
    expect(sent()).toEqual([
      {
        org: "acme",
        namespace: "team",
        task_id: "",
        action: "label",
        item_id: "i-1",
        decisions,
        revisions: { "i-1": 3, "i-2": 1 },
        if_version: 2,
      },
    ]);
  });
});
