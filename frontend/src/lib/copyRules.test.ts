import { describe, expect, it } from "vitest";
import type { CopyRule, CopyRuleConditions } from "../api/copyRules";
import { escapeRegExp, opNames } from "../test/opNames";
import {
  EMPTY_FORM,
  RULE_ID,
  UNREADABLE,
  conditionsWords,
  formOf,
  ruleWords,
  sameConditions,
  selects,
  toConditions,
} from "./copyRules";

// What a copy rule selects, in words: the one place the wording lives.

const ALL: CopyRuleConditions = {
  memory_type: "decision",
  key_prefix: "team/",
  tags_all: ["a", "b"],
  tags_any: ["c", "d"],
  pinned: true,
  verified: true,
  updated_within_days: 30,
  agent: "planner",
};

const rule = (over: Partial<CopyRule> = {}): CopyRule => ({
  rule_id: "runbooks",
  from_namespace: "ops",
  conditions: { key_prefix: "runbooks/" },
  enabled: false,
  revision: 1,
  owner: "olga@example.com",
  created_at: "2026-03-04T10:00:00",
  updated_at: "2026-03-04T10:00:00",
  readable: true,
  ...over,
});

describe("conditionsWords", () => {
  it("words every condition, alone and together", async () => {
    expect(conditionsWords({ memory_type: "decision" })).toBe("type decision");
    expect(conditionsWords({ key_prefix: "team/" })).toBe("key starts with team/");
    expect(conditionsWords({ tags_all: ["a", "b"] })).toBe("has all of: a, b");
    expect(conditionsWords({ tags_any: ["a", "b"] })).toBe("has any of: a, b");
    expect(conditionsWords({ pinned: true })).toBe("pinned");
    expect(conditionsWords({ verified: true })).toBe("verified by another person");
    expect(conditionsWords({ pinned: true, updated_within_days: 30 })).toBe("pinned; updated in the last 30 days");
    expect(conditionsWords({ pinned: true, updated_within_days: 1 })).toBe("pinned; updated in the last day");
    expect(conditionsWords({ pinned: true, agent: "planner" })).toBe("pinned; from agent planner");
    // Every condition, in the order a rule states them, whatever the order of the keys.
    const together =
      "type decision; key starts with team/; has all of: a, b; has any of: c, d; pinned; " +
      "verified by another person; updated in the last 30 days; from agent planner";
    expect(conditionsWords(ALL)).toBe(together);
    expect(conditionsWords(Object.fromEntries(Object.entries(ALL).reverse()))).toBe(together);
    // No operation is rendered, and no condition by its field name (the ones that are not
    // plain words: `pinned` is both).
    const { names } = await opNames();
    const fields = Object.keys(ALL).filter((k) => k.includes("_"));
    const banned = new RegExp(`(${[...names, ...fields].map(escapeRegExp).join("|")})`);
    expect(together).not.toMatch(banned);
    expect(UNREADABLE).not.toMatch(banned);
  });

  it("words nothing for conditions it cannot read", () => {
    // A condition this dashboard does not know: the rest would read as a wider rule.
    expect(conditionsWords({ key_prefix: "team/", read_by_at_least: 3 })).toBeNull();
    // One named as a property every object inherits is as unknown as any other.
    expect(conditionsWords({ key_prefix: "team/", constructor: 1 })).toBeNull();
    expect(conditionsWords({ key_prefix: "team/", toString: "a" })).toBeNull();
    // A known condition with a value it does not take.
    expect(conditionsWords({ pinned: false, key_prefix: "team/" })).toBeNull();
    expect(conditionsWords({ tags_all: "a" })).toBeNull();
    expect(conditionsWords({ key_prefix: "" })).toBeNull();
    expect(conditionsWords({ pinned: true, updated_within_days: 0 })).toBeNull();
    // A window or an agent alone selects nothing a rule may select.
    expect(conditionsWords({ agent: "planner", updated_within_days: 30 })).toBeNull();
    expect(conditionsWords({})).toBeNull();
  });
});

describe("ruleWords", () => {
  it("words a rule the server reads, and none it marks unreadable", () => {
    expect(ruleWords(rule())).toBe("key starts with runbooks/");
    // The server's mark wins over conditions this dashboard could word.
    expect(ruleWords(rule({ readable: false }))).toBeNull();
    expect(ruleWords(rule({ conditions: { key_prefix: "runbooks/", later: 1 } }))).toBeNull();
  });
});

describe("the rule form", () => {
  it("takes a name as the server does", () => {
    for (const ok of ["a", "runbooks", "team-runbooks_2", "9lives", "a".repeat(64)]) expect(ok).toMatch(RULE_ID);
    for (const bad of ["", "Runbooks", "-a", "_a", "a b", "a.b", "a".repeat(65)]) expect(bad).not.toMatch(RULE_ID);
  });

  it("sends only the conditions that are set", () => {
    expect(toConditions(EMPTY_FORM)).toEqual({});
    // A field that holds only spaces states no condition.
    expect(toConditions({ ...EMPTY_FORM, keyPrefix: "  ", agent: " ", days: " " })).toEqual({});
    // A key prefix and an agent go as the field holds them: a key is a free string, so a
    // space at either end is part of what the rule matches.
    expect(
      toConditions({
        type: "decision",
        keyPrefix: " team/ ",
        tagsAll: ["b", "a"],
        tagsAny: [],
        pinned: true,
        verified: false,
        days: "30",
        agent: " planner ",
      }),
    ).toEqual({
      memory_type: "decision",
      key_prefix: " team/ ",
      tags_all: ["b", "a"],
      pinned: true,
      updated_within_days: 30,
      agent: " planner ",
    });
  });

  it("needs one selecting condition: a window or an agent alone is none", () => {
    expect(selects({})).toBe(false);
    expect(selects({ agent: "planner", updated_within_days: 30 })).toBe(false);
    for (const one of [
      { memory_type: "decision" },
      { key_prefix: "team/" },
      { tags_all: ["a"] },
      { tags_any: ["a"] },
      { pinned: true as const },
      { verified: true as const },
    ])
      expect(selects(one), JSON.stringify(one)).toBe(true);
  });

  it("reads a stored rule back into the form", () => {
    expect(toConditions(formOf(ALL))).toEqual(ALL);
    expect(formOf({ key_prefix: "team/" })).toEqual({ ...EMPTY_FORM, keyPrefix: "team/" });
    // A stored space at either end comes back as stored: without it the prefix would
    // match other keys.
    const spaced: CopyRuleConditions = { key_prefix: "release ", agent: " planner" };
    expect(toConditions(formOf(spaced))).toEqual(spaced);
    expect(sameConditions(toConditions(formOf(spaced)), spaced)).toBe(true);
  });

  it("calls two bodies the same when they select the same memories", () => {
    expect(sameConditions({ tags_all: ["b", "a", "a"], pinned: true }, { pinned: true, tags_all: ["a", "b"] })).toBe(
      true,
    );
    expect(sameConditions({ tags_all: ["a"] }, { tags_any: ["a"] })).toBe(false);
    expect(sameConditions({ key_prefix: "team/" }, { key_prefix: "team/", agent: "planner" })).toBe(false);
  });
});
