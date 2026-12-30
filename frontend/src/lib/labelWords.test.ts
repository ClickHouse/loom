import { describe, expect, it } from "vitest";
import type { Withheld } from "../api/labels";
import { drawnFromLine, keptRowLine, keptSaveNotice } from "./labelWords";

// The notice before a kept save names at most three items and counts the rest, from the
// items the server names and the total it counts, which a lower item limit can leave apart.
const kept = (items: string[] | null, items_total?: number): Withheld => ({
  reason: "kept",
  message: "",
  kept_in: { namespace: "team~derived", user_id: "user:ada@example.com#kept" },
  ways_forward: [],
  items,
  items_total,
});
const notice = (drawsOn: string) =>
  `Saves privately, for you only: it draws on ${drawsOn}, which not every reader of team may open.`;

// The server names at most `write_label_max_items` items and counts them all.
describe("drawnFromLine", () => {
  it.each([
    [["Q3 plan"], undefined, "Drawn from: Q3 plan"],
    [["Q3 plan", "Pricing"], 2, "Drawn from: Q3 plan, Pricing"],
    [["Q3 plan", "Pricing"], 1200, "Drawn from: Q3 plan, Pricing and 1,198 more"],
    [[], 3, null],
    [null, undefined, null],
  ])("names the items and counts the rest (%#)", (items, total, line) => {
    expect(drawnFromLine(items, total)).toBe(line);
  });
});

describe("keptSaveNotice", () => {
  it.each([
    [kept(["Q3 plan"], 1), notice("Q3 plan")],
    [kept(["Q3 plan", "Pricing"], 2), notice("Q3 plan and Pricing")],
    [kept(["A", "B", "C", "D", "E"], 5), notice("A, B, C and 2 more")],
    // The server named two of five: three are unnamed, none dropped.
    [kept(["A", "B"], 5), notice("A, B and 3 more")],
    [kept(["A", "B", "C"], 3), notice("A, B and C")],
    [kept(["A", "B", "C"]), notice("A, B and C")],
  ])("names the items and counts the rest (%#)", (withheld, line) => {
    expect(keptSaveNotice(withheld, "team")).toBe(line);
  });

  it("names no item the server does not name", () => {
    expect(keptSaveNotice(kept(null, 4), "team")).toBe(
      "Saves privately, for you only: it draws on items that not every reader of team may open.",
    );
  });
});

describe("keptRowLine", () => {
  it("names the target its readers are counted in", () => {
    expect(keptRowLine("team")).toBe(
      "Kept in your own scope: not every reader of team may open the items it draws on.",
    );
  });

  // A row kept in a personal collection has no target of its own.
  it("names no target for a row kept in a personal collection", () => {
    expect(keptRowLine("col-me-ada")).toBe("Kept in your own scope: it draws on items that not everyone may open.");
  });
});
