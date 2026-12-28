import { describe, expect, it } from "vitest";
import { coveredWords, HIDDEN_REGISTRATION, overlapLine, registeredWarnings } from "./sourceCovering";

describe("sourceCovering", () => {
  it("words a covered count and an overlap, a hidden registration unnamed", () => {
    expect(coveredWords(1)).toBe("1 item readable through a shared source of the same workspace, not stored again");
    expect(coveredWords(1200)).toMatch(/^1,200 items /);
    expect(overlapLine({ namespace: "eng", name: "wiki", items: 3 })).toBe("eng/wiki: 3 items in common");
    expect(overlapLine({ namespace: "", name: "", items: 1 })).toBe(`${HIDDEN_REGISTRATION}: 1 item in common`);
  });

  // Fails when a warning code this dashboard does not word is shown as one it knows.
  it("keeps only the warnings it knows", () => {
    const known = { code: "already_registered", message: "m", registrations: [] };
    expect(registeredWarnings([known, { ...known, code: "later_code" }])).toEqual([known]);
    expect(registeredWarnings(undefined)).toEqual([]);
  });
});
