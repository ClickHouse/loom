/**
 * The order the Structure list and the Parent type select read entity types in: each type
 * right after its parent type, siblings by name, the other terms in place, and a type cut from
 * its chain at the top level.
 */
import { describe, expect, it } from "vitest";
import { subtreeOf, treeOrder } from "./treeOrder";

const type = (name: string, parent_type = "") => ({ kind: "entity_type", name, parent_type });

describe("treeOrder", () => {
  it("puts each type under its parent type, by name, and keeps the other terms in place", () => {
    const entries = [
      type("worker", "microservice"),
      { kind: "relation_verb", name: "owns" },
      type("microservice", "service"),
      type("service"),
      type("checkout", "microservice"),
    ];
    expect(treeOrder(entries).map((p) => [p.entry.name, p.depth])).toEqual([
      ["owns", 0],
      ["service", 0],
      ["microservice", 1],
      ["checkout", 2],
      ["worker", 2],
    ]);
  });

  it("puts a pending subtype among its accepted siblings by name: pending first is for top-level types", () => {
    // As the Structure list passes them: pending first, then kind and name.
    const entries = [
      { ...type("draft"), status: "pending" },
      { ...type("zeta", "service"), status: "pending" },
      type("alpha", "service"),
      type("service"),
      { kind: "relation_verb", name: "owns" },
    ];
    expect(treeOrder(entries).map((p) => [p.entry.name, p.depth])).toEqual([
      ["draft", 0],
      ["service", 0],
      ["alpha", 1],
      ["zeta", 1],
      ["owns", 0],
    ]);
  });

  it("lists a type whose parent type is not listed, one naming itself and a loop at the top level, among the types", () => {
    const entries = [
      type("b", "a"),
      type("a", "b"),
      type("orphan", "retired"),
      type("self", "self"),
      { kind: "relation_verb", name: "owns" },
    ];
    expect(treeOrder(entries).map((p) => [p.entry.name, p.depth])).toEqual([
      ["b", 0],
      ["a", 1],
      ["orphan", 0],
      ["self", 0],
      ["owns", 0],
    ]);
  });
});

describe("subtreeOf", () => {
  it("holds the type and every type below it, and ends on a loop", () => {
    const entries = [type("service"), type("microservice", "service"), type("worker", "microservice"), type("host")];
    expect(subtreeOf(entries, "service")).toEqual(new Set(["service", "microservice", "worker"]));
    expect(subtreeOf([type("a", "b"), type("b", "a")], "a")).toEqual(new Set(["a", "b"]));
  });
});
