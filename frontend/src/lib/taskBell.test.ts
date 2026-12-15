import { describe, expect, it } from "vitest";
import type { InboxCount, QuestionCountRow } from "../api/tasks";
import { attentionByInbox, bellLabel, bellParts, questionCounts } from "./taskBell";

const counts: InboxCount[] = [
  { inbox: "a", status: "triage", blocked_on: "", n: 2, oldest: "2026-09-20T01:00:00" },
  { inbox: "a", status: "todo", blocked_on: "", n: 9, oldest: "2026-09-20T02:00:00" },
  { inbox: "b", status: "blocked", blocked_on: "human", n: 1, oldest: "2026-09-19T00:00:00" },
  { inbox: "b", status: "blocked", blocked_on: "sender", n: 4, oldest: "2026-09-18T00:00:00" },
  { inbox: "c", status: "done", blocked_on: "", n: 40, oldest: null },
  { inbox: "d", status: "blocked", blocked_on: "external", n: 2, oldest: "2026-09-17T00:00:00" },
  // Questions are blocked on a person too, split by for_me: the questions part counts them.
  {
    inbox: "questions-team",
    status: "blocked",
    blocked_on: "human",
    for_me: true,
    n: 3,
    oldest: "2026-09-16T00:00:00",
  },
  { inbox: "questions-team", status: "blocked", blocked_on: "human", for_me: false, n: 1, oldest: null },
];

describe("the bell's task parts", () => {
  it("count triage and blocked-on-a-person, never the queue, the finished, a block on the sender or a question", () => {
    expect(bellParts(counts)).toEqual({ triage: 2, blocked: 1 });
    expect(bellParts([])).toEqual({ triage: 0, blocked: 0 });
  });

  it("list the inboxes with something waiting on a person, splitting the blocks, and no question inbox", () => {
    expect(attentionByInbox(counts)).toEqual([
      { inbox: "a", triage: 2, blockedHuman: 0, blockedOther: 0, oldest: "2026-09-20T01:00:00" },
      { inbox: "b", triage: 0, blockedHuman: 1, blockedOther: 4, oldest: "2026-09-19T00:00:00" },
    ]);
  });
});

describe("questionCounts", () => {
  const row = (over: Partial<QuestionCountRow>): QuestionCountRow => ({
    namespace: "team",
    inbox: "questions-team",
    for_me: true,
    n: 1,
    oldest: "2026-09-20T00:00:00",
    ...over,
  });

  it("sums each inbox's two for_me rows, for you and in all", () => {
    const q = questionCounts([
      row({ n: 2, oldest: "2026-09-20T05:00:00" }),
      row({ for_me: false, n: 3, oldest: "2026-09-19T00:00:00" }),
      row({ namespace: "factory", inbox: "questions-factory", n: 1, oldest: "2026-09-18T00:00:00" }),
      row({ namespace: "other", inbox: "questions-other", for_me: false, n: 4, oldest: "2026-09-10T00:00:00" }),
    ]);
    expect(q.forMe).toBe(3);
    expect(q.all).toBe(10);
    // The oldest for you, never the oldest of another person's.
    expect(q.oldestForMe).toBe("2026-09-18T00:00:00");
    expect(q.inboxes).toEqual([
      { namespace: "factory", inbox: "questions-factory", forMe: 1, all: 1, oldestForMe: "2026-09-18T00:00:00" },
      { namespace: "team", inbox: "questions-team", forMe: 2, all: 5, oldestForMe: "2026-09-20T05:00:00" },
      { namespace: "other", inbox: "questions-other", forMe: 0, all: 4, oldestForMe: null },
    ]);
  });

  it("counts nothing from no rows", () => {
    expect(questionCounts([])).toEqual({ forMe: 0, all: 0, oldestForMe: null, inboxes: [] });
  });
});

describe("bellLabel", () => {
  it("names each part there is, singular or plural", () => {
    expect(bellLabel({ triage: 0, blocked: 1 }, 1)).toBe("1 question for you, 1 task blocked on a person");
    expect(bellLabel({ triage: 2, blocked: 3 }, 2)).toBe(
      "2 questions for you, 2 tasks in triage, 3 tasks blocked on a person",
    );
    expect(bellLabel({ triage: 1, blocked: 0 }, 0)).toBe("1 task in triage");
  });

  it("reads as the bell's name with nothing waiting", () => {
    expect(bellLabel({ triage: 0, blocked: 0 }, 0)).toBe("Tasks waiting for a person");
  });
});
