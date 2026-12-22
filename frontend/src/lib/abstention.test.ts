import { describe, expect, it } from "vitest";
import type { AnswerScope } from "../api/assistantChat";
import { repositoryText } from "../test/opNames";
import { abstentionLines, isNotSearched, wrapUpLine } from "./abstention";

// The abstention and wrap-up rules, case by case from the shared fixture every client that
// shows them is tested against. null in a frontend-only checkout, which has no tests tree.
type Case = { id: string; scope: AnswerScope; lines: { searched: string | null; not_searched: string[] } };
type WrapUpCase = { id: string; wrapped_up: boolean; not_checked: AnswerScope["notChecked"]; line: string | null };
const text = await repositoryText("tests/fixtures", "abstention_lines.json");
const fixture = text === null ? null : (JSON.parse(text) as { cases: Case[]; wrap_up_cases: WrapUpCase[] });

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
  it.skipIf(fixture === null).each(fixture?.wrap_up_cases ?? [])("$id", ({ wrapped_up, not_checked, line }) => {
    const scope: AnswerScope = { searched: [], coverage: [], wrappedUp: wrapped_up, notChecked: not_checked };
    expect(wrapUpLine(scope)).toBe(line);
  });
});
