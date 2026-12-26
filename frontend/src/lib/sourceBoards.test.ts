import { describe, expect, it } from "vitest";
import { ApiError } from "./errors";
import {
  boardNumber,
  boardRuleProblems,
  boardRulesOf,
  boardsMaxLine,
  itemBoards,
  repositoryOf,
  sameBoards,
} from "./sourceBoards";

describe("sourceBoards", () => {
  it("finds the first repository item of an owner in item order, whatever its case", () => {
    const items = [
      { type: "channel", owner: "acme" },
      { type: "repository", owner: "Acme", name: "api" },
      { type: "repository", owner: "acme", name: "web" },
    ];
    expect(repositoryOf(items, "acme")).toBe(1);
    expect(repositoryOf(items, "beta")).toBe(-1);
  });

  it("reads an item's board numbers and compares two selections as sets", () => {
    expect(itemBoards({ boards: [3, 7] })).toEqual([3, 7]);
    expect(itemBoards({})).toEqual([]);
    expect(sameBoards([7, 3], [3, 7, 7])).toBe(true);
    expect(sameBoards([3], [3, 7])).toBe(false);
  });

  it("takes a whole board number from 1 to GitHub's highest", () => {
    expect(boardNumber(" 12 ")).toBe(12);
    expect(boardNumber("0")).toBeNull();
    expect(boardNumber("1.5")).toBeNull();
    expect(boardNumber("2147483648")).toBeNull();
  });

  it("reads board rules one per line, each once, and bounds them", () => {
    expect(boardRulesOf(" Roadmap *\n\nPlan *\nRoadmap *")).toEqual(["Roadmap *", "Plan *"]);
    expect(boardRuleProblems(Array.from({ length: 21 }, (_, i) => `r${i}`))).toEqual([
      "A source takes at most 20 board rules.",
    ]);
    expect(boardRuleProblems(["x".repeat(101)])).toEqual(["Each board rule is at most 100 characters."]);
  });

  it("words a refusal past the board cap and nothing else", () => {
    const capped = new ApiError({
      status: 422,
      code: "BOARDS_MAX",
      message: "",
      detail: { selected: 51, limit: 50 },
    });
    expect(boardsMaxLine(capped)).toBe(
      "These changes select 51 boards, and a source reads at most 50. Remove some boards before saving.",
    );
    expect(boardsMaxLine(new ApiError({ status: 422, code: "BAD_CONFIG", message: "no" }))).toBeNull();
  });
});
