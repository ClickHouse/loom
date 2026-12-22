import { describe, expect, it } from "vitest";
import type { AnswerScope } from "../api/assistantChat";
import { repositoryText } from "../test/opNames";
import { abstentionLines, isNotSearched, wrapUpLine } from "./abstention";

// The abstention rule, case by case from the shared fixture every client that shows an
// abstention is tested against. null in a frontend-only checkout, which has no tests tree.
type Case = { id: string; scope: AnswerScope; lines: { searched: string | null; not_searched: string[] } };
const text = await repositoryText("tests/fixtures", "abstention_lines.json");
const fixture = text === null ? null : (JSON.parse(text) as { cases: Case[] });

describe("abstentionLines", () => {
  it.skipIf(fixture === null).each(fixture?.cases ?? [])("$id", ({ scope, lines }) => {
    expect(abstentionLines(scope)).toEqual({ searched: lines.searched, notSearched: lines.not_searched });
  });

  it("keeps the order of the coverage legs", () => {
    const scope: AnswerScope = {
      searched: [],
      coverage: [
        { leg: "tracker", state: "refused", reason: "" },
        { leg: "memory", state: "not_found", reason: "" },
      ],
      wrappedUp: false,
      notChecked: [],
    };
    expect(abstentionLines(scope).notSearched).toEqual([
      "Not searched: issues and releases (refused)",
      "Not searched: memory (not found)",
    ]);
  });
});

describe("isNotSearched", () => {
  it("lists a narrowing reason on a leg that was not skipped", () => {
    expect(isNotSearched({ leg: "knowledge", state: "cut_off", reason: "identity" })).toBe(true);
    expect(isNotSearched({ leg: "knowledge", state: "skipped", reason: "identity" })).toBe(false);
  });
});

describe("wrapUpLine", () => {
  const scope = (wrappedUp: boolean, ...labels: string[]): AnswerScope => ({
    searched: [],
    coverage: [],
    wrappedUp,
    notChecked: labels.map((label) => ({ op: "knowledge.search", label })),
  });

  it("names each distinct call it did not check, in order", () => {
    expect(wrapUpLine(scope(true, "Searching Wiki", "Searching memories", "Searching Wiki"))).toBe(
      "I stopped early; not checked: Searching Wiki; Searching memories.",
    );
  });

  it("says only that it stopped early when no call was refused", () => {
    expect(wrapUpLine(scope(true))).toBe("I stopped early.");
  });

  it("gives no line for an answer that did not wrap up", () => {
    expect(wrapUpLine(scope(false, "Searching Wiki"))).toBeNull();
  });
});
