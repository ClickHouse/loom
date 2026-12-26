import { describe, expect, it } from "vitest";
import { RELATION_DEFAULTS, type OntologyEntry } from "../../api/structure";
import { copyFields, inheritedActions, undoOf } from "./InheritedActions";

const entry = (extra: Partial<OntologyEntry> = {}): OntologyEntry => ({
  kind: "relation_verb",
  name: "caused_by",
  status: "accepted",
  description: "",
  cardinality: "",
  created_by: "",
  updated_at: "",
  usage_notes: "",
  code_refs: [],
  code_refs_declared: [],
  code_refs_hidden: 0,
  code_refs_unread: false,
  transitive: false,
  rejected: false,
  reserved: false,
  shadowed: false,
  ...RELATION_DEFAULTS,
  origin: "seed",
  memory_facts: false,
  ...extra,
});

describe("inheritedActions on an org term", () => {
  // Fails if a namespace could retire an org term, or choose memory-facts use for one,
  // which only a seed relation has.
  it.each([
    ["followed", {}, ["hide"]],
    ["copied", { copy_of: "org" as const }, ["follow", "hide"]],
    ["hidden", { hidden: true }, ["show"]],
    ["retired at the org", { off_at_org: "retired" as const }, ["hide"]],
  ])("a namespace offers the %s org term its actions", (_, extra, want) => {
    const e = entry({ kind: "entity_type", name: "customer", origin: "org", memory_facts: null, ...extra });
    expect(inheritedActions(e)).toEqual(want);
  });

  it("the org scope offers its own terms none: the org retires them", () => {
    expect(inheritedActions(entry({ kind: "entity_type", origin: "org", memory_facts: null }), true)).toEqual([]);
  });
});

describe("inheritedActions", () => {
  it.each([
    ["an own term", { origin: "namespace" as const }, []],
    ["a seed relation memory facts do not use", {}, ["use_for_memory_facts", "hide"]],
    ["a seed relation memory facts use", { memory_facts: true }, ["stop_using_for_memory_facts", "hide"]],
    ["a copy", { copy_of: "seed" as const }, ["follow", "use_for_memory_facts", "hide"]],
    ["a pending copy", { copy_of: "seed" as const, status: "pending" as const }, ["follow", "hide"]],
    ["a hidden term", { status: "tombstoned" as const, hidden: true, copy_of: "seed" as const }, ["show"]],
    ["a seed term of no memory-facts use", { kind: "entity_type" as const, memory_facts: null }, ["hide"]],
  ])("offers %s its changes in order", (_, extra, actions) => {
    expect(inheritedActions(entry(extra))).toEqual(actions);
  });
});

describe("undoOf", () => {
  it.each([
    ["hide", {}, "show"],
    ["hide", { status: "pending" as const }, "show"],
    ["show", {}, "hide"],
    // a decision relation is never hidden
    ["show", { reserved: true }, null],
    ["follow", {}, "copy"],
    ["follow", { status: "pending" as const }, null],
    ["use_for_memory_facts", { memory_facts_own: false }, "inherit_memory_facts"],
    ["use_for_memory_facts", { memory_facts_own: true, memory_facts: false }, "stop_using_for_memory_facts"],
    ["stop_using_for_memory_facts", { memory_facts_own: false, memory_facts: true }, "inherit_memory_facts"],
    ["stop_using_for_memory_facts", { memory_facts_own: true, memory_facts: true }, "use_for_memory_facts"],
    ["inherit_memory_facts", { memory_facts_own: true, memory_facts: true }, "use_for_memory_facts"],
    ["inherit_memory_facts", { memory_facts_own: true, memory_facts: false }, "stop_using_for_memory_facts"],
  ] as const)("undoes %s from %o with %s", (action, previous, back) => {
    expect(undoOf(action, entry(previous))).toBe(back);
  });
});

describe("copyFields", () => {
  it("is every relation field of the copy, a missing one at its default", () => {
    const copy = entry({ inverse: "fixed_in", aliases: ["resolves"], direction: undefined });
    expect(copyFields(copy)).toEqual({ ...RELATION_DEFAULTS, inverse: "fixed_in", aliases: ["resolves"] });
  });
});
