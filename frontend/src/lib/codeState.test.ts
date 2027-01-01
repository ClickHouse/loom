import { describe, expect, it } from "vitest";
import type { CodeLink, MemoryDetail } from "../api";
import { codeBadge, codeMark, hiddenForCode } from "./codeState";

const link = (over: Partial<CodeLink> = {}): CodeLink => ({
  code_namespace: "code-a",
  path: "src/auth.py",
  symbol: "refresh_token",
  state: "changed",
  changed_since: "9b5c03f1d2e4",
  ...over,
});

const memory = (over: Partial<MemoryDetail>): MemoryDetail => ({
  found: true,
  value: "tokens refresh twice",
  memory_type: "semantic",
  confidence: 1,
  version: 1,
  pinned: false,
  created_at: "2026-12-01T09:00:00Z",
  ...over,
});
const mark = (over: Partial<MemoryDetail>) => codeMark(memory(over));

describe("codeBadge", () => {
  it("words the three states of code that changed under the memory, and no other", () => {
    expect(codeBadge("changed")).toEqual({ text: "Code changed", state: "warning" });
    expect(codeBadge("unresolved")).toEqual({ text: "Possibly renamed", state: "warning" });
    expect(codeBadge("missing")).toEqual({ text: "Code removed", state: "danger" });
    for (const state of ["fresh", "moved", "unlinked", "toString", "", undefined]) expect(codeBadge(state)).toBeNull();
  });
});

describe("hiddenForCode", () => {
  const gone = link({ state: "missing" });

  it("hides a memory whose every link is missing, under any policy but flag", () => {
    const all = memory({ code: [gone, { ...gone, symbol: "rotate" }], status: "active", verification: "stale" });
    expect(["", "retire_removed", "revise", "flag"].map((policy) => hiddenForCode(all, policy))).toEqual([
      true,
      true,
      true,
      false,
    ]);
    expect(hiddenForCode(all)).toBe(true);
  });

  it("hides a memory with one stale link under retire_stale, a list that may be cut too", () => {
    const hides = (over: Partial<MemoryDetail>) => hiddenForCode(memory(over), "retire_stale");
    const current = link({ state: "fresh" });
    for (const state of ["changed", "unresolved", "missing"] as const) {
      expect(hides({ code: [current, link({ state })] })).toBe(true);
      expect(hides({ code: [link({ state })], pinned: true })).toBe(false);
      expect(hides({ code: [link({ state, confirmed: true })] })).toBe(false);
    }
    expect(hides({ code: Array.from({ length: 32 }, () => gone) })).toBe(true);
    expect(hides({ code: [current, link({ state: "moved" })] })).toBe(false);
    expect(hides({ code: [] })).toBe(false);
  });

  it.each<[string, Partial<MemoryDetail>]>([
    ["one link is current", { code: [gone, link({ state: "fresh" })] }],
    ["one link was possibly renamed", { code: [gone, link({ state: "unresolved" })] }],
    ["somebody cleared the mark", { code: [{ ...gone, confirmed: true }] }],
    ["it has no link", { code: [] }],
    ["it is pinned", { pinned: true }],
    ["it is locked", { lock_mode: "no_delete" }],
    ["a person verified it", { verification: "human" }],
    ["its links may have been cut", { code: Array.from({ length: 32 }, () => gone) }],
    ["search leaves it out for its status", { status: "superseded" }],
  ])("does not when %s", (_when, over) => {
    expect(hiddenForCode(memory({ code: [gone], ...over }))).toBe(false);
  });
});

describe("codeMark", () => {
  it("names the changed code, its file and the commit", () => {
    expect(mark({ code: [link()] })).toBe("Code changed: `refresh_token` in `src/auth.py`, commit 9b5c03f.");
    expect(mark({ code: [link({ symbol: "", state: "missing", changed_since: "" })] })).toBe(
      "Code removed: `src/auth.py`.",
    );
  });

  it("names the worst link and counts the other marked ones", () => {
    const code = [
      link({ symbol: "a" }),
      link({ symbol: "b", state: "unresolved" }),
      link({ symbol: "c", state: "moved", changed_since: "" }),
      link({ symbol: "d", state: "missing", confirmed: true }),
    ];
    expect(mark({ code })).toBe(
      "Possibly renamed: `b` in `src/auth.py`, commit 9b5c03f, and 1 more under Linked code.",
    );
  });

  it("says what the linked code relies on when no link is marked, and nothing without either", () => {
    const note =
      "Code it relies on changed: `rate` in `rules.py`, commit 1111111. Read it before you rely on this note.";
    expect(mark({ code: [link({ state: "fresh", changed_since: "" })], dependencies_note: note })).toBe(note);
    expect(mark({ code: [link({ confirmed: true }), link({ state: "moved" })] })).toBeNull();
    expect(mark({})).toBeNull();
  });
});
