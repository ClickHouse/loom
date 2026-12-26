// The namespaces an answer may read besides its home one, as the picker and the Answers tab
// offer them.
import { describe, expect, it } from "vitest";
import type { CollectionEntry, MyNamespaceEntry } from "../api";
import {
  atLimit,
  chipLabel,
  chosenFor,
  filtered,
  nameLabel,
  pickerGroups,
  preselected,
  readNames,
  shownNames,
  titlesOf,
} from "./answerSet";
import { homeKind, overLimit } from "./answerSetWords";
import { repeatedLooks } from "./collections";
import { ApiError } from "./errors";

const row = (namespace: string, extra: Partial<MyNamespaceEntry> = {}): MyNamespaceEntry => ({
  namespace,
  role: "viewer",
  status: "active",
  visibility: "private",
  description: "",
  joined_at: null,
  is_new: false,
  ...extra,
});

const collection = (namespace: string, extra: Partial<CollectionEntry> = {}): CollectionEntry => ({
  namespace,
  parent: "",
  personal: false,
  role: "viewer",
  ...extra,
});

describe("readNames", () => {
  it("lists each collection the caller reads, then each active list_mine row it does not name, once", () => {
    const names = readNames(
      [
        row("docs", { kind: "memory" }),
        row("col-a", { kind: "collection", title: "Later" }),
        row("col-mine", { kind: "collection", title: "Mine" }),
        row("asked", { status: "pending" }),
        row("docs", { role: "jwt" }),
      ],
      [
        collection("col-a", { title: " Archive " }),
        // Shared with a group the caller is in: list_mine does not name it.
        collection("col-group", { title: "Handbook" }),
        collection("col-group", { title: "Again" }),
        collection("col-me-x", { personal: true }),
      ],
    );
    expect(names).toEqual([
      { namespace: "col-a", title: "Archive", collection: true },
      { namespace: "col-group", title: "Handbook", collection: true },
      { namespace: "col-me-x", title: "My files", collection: false },
      { namespace: "docs", title: "docs", collection: false },
      { namespace: "col-mine", title: "Mine", collection: true },
    ]);
  });

  it("names an untitled row by its name, and lists none of either when both are empty", () => {
    expect(readNames([row("col-blank", { kind: "collection", title: "  " })], [])).toEqual([
      { namespace: "col-blank", title: "col-blank", collection: true },
    ]);
    expect(readNames([], [])).toEqual([]);
  });
});

describe("titlesOf", () => {
  it("maps each name to its title", () => {
    const titles = titlesOf(readNames([row("docs")], [collection("col-a", { title: "Archive" })]));
    expect([...titles]).toEqual([
      ["col-a", "Archive"],
      ["docs", "docs"],
    ]);
  });
});

describe("pickerGroups", () => {
  it("puts collections apart from every other kind, and drops the home", () => {
    const names = readNames(
      [
        row("docs", { kind: "memory" }),
        row("col-b", { kind: "collection", title: "Release notes" }),
        row("scratch"),
        row("me", { kind: "personal" }),
        row("repo", { kind: "code" }),
        row("asked", { status: "pending" }),
        row("docs-public", { kind: "memory" }),
      ],
      [collection("col-a", { title: "Archive" }), collection("col-me-x", { personal: true })],
    );
    const { groups, listed } = pickerGroups(names, "docs");
    expect(groups).toEqual([
      { label: "Collections", names: ["col-a", "col-b"] },
      { label: "Personal and working namespaces", names: ["docs-public", "me", "col-me-x", "repo", "scratch"] },
    ]);
    expect([...listed].sort()).toEqual(["col-a", "col-b", "col-me-x", "docs-public", "me", "repo", "scratch"]);
  });

  it("drops an empty group", () => {
    expect(pickerGroups(readNames([row("docs"), row("team")], []), "docs").groups).toEqual([
      { label: "Personal and working namespaces", names: ["team"] },
    ]);
  });

  it("puts each name besides that it does not list after the listed ones of its kind, in its order, once", () => {
    const names = readNames([row("docs"), row("team")], [collection("col-b")]);
    const also = ["zeta", "col-gone", "alpha", "zeta", "team", "docs"];
    const { groups, listed } = pickerGroups(names, "docs", also);
    expect(groups).toEqual([
      { label: "Collections", names: ["col-b", "col-gone"] },
      { label: "Personal and working namespaces", names: ["team", "zeta", "alpha"] },
    ]);
    // Only what the caller reads is listed.
    expect([...listed].sort()).toEqual(["col-b", "team"]);
    // A group only such names fill is kept.
    expect(pickerGroups([], "docs", ["col-gone"]).groups).toEqual([{ label: "Collections", names: ["col-gone"] }]);
  });
});

describe("homeKind", () => {
  it("is a collection for a collection's address, else a namespace", () => {
    expect(homeKind("col-ab12")).toBe("collection");
    expect(homeKind("docs")).toBe("namespace");
  });
});

describe("preselected", () => {
  it("keeps the stored names the caller reads, in stored order", () => {
    expect(preselected(["docs-public", "docs-restricted"], new Set(["docs", "docs-public"]))).toEqual(["docs-public"]);
    expect(preselected(["b", "a"], new Set(["a", "b"]))).toEqual(["b", "a"]);
  });

  it("is empty when the server returns no set", () => {
    expect(preselected(null, new Set(["docs"]))).toEqual([]);
  });
});

describe("chosenFor", () => {
  const listed = new Set(["a", "b", "c", "d", "e"]);

  it("prefers the remembered choice but drops names no longer listed", () => {
    expect(chosenFor(["a", "gone"], ["b"], listed, 0)).toEqual(["a"]);
    expect(chosenFor([], ["b"], listed, 0)).toEqual([]);
  });

  it("starts from the preselection when nothing is remembered", () => {
    expect(chosenFor(null, ["b", "c"], listed, 0)).toEqual(["b", "c"]);
  });

  it("cuts to the limit, the home counted", () => {
    expect(chosenFor(["a", "b", "c", "d", "e"], [], listed, 3)).toEqual(["a", "b"]);
  });
});

describe("chipLabel", () => {
  const mine = titlesOf(readNames([], [collection("col-ab12", { title: "Team docs" })]));

  it("names the home and how many more an answer reads", () => {
    expect(chipLabel("docs", ["a", "b"], mine)).toBe("Reads: docs +2");
    expect(chipLabel("docs", [], mine)).toBe("Reads: docs");
    expect(chipLabel("col-ab12", ["a"], mine)).toBe("Reads: Team docs +1");
  });

  it("names the default set while nothing is chosen", () => {
    expect(chipLabel("docs", null, mine)).toBe("Reads: default set");
  });
});

describe("nameLabel", () => {
  const mine = titlesOf(
    readNames(
      [row("col-x", { kind: "collection", title: "Release notes" }), row("col-untitled", { kind: "collection" })],
      [collection("col-a", { title: "Notes" }), collection("col-b", { title: "Notes" })],
    ),
  );
  const repeated = repeatedLooks(["Release notes", "col-untitled", "Notes", "Notes"]);

  it("names a collection by its title, else by its name", () => {
    expect(nameLabel("col-x", mine, repeated)).toBe("Release notes");
    expect(nameLabel("col-untitled", mine, repeated)).toBe("col-untitled");
    expect(nameLabel("elsewhere", mine, repeated)).toBe("elsewhere");
  });

  it("adds the name after a title two collections share", () => {
    expect(nameLabel("col-a", mine, repeated)).toBe("Notes (col-a)");
    expect(nameLabel("col-b", mine, repeated)).toBe("Notes (col-b)");
  });
});

describe("atLimit", () => {
  it("counts the home toward the limit", () => {
    expect(atLimit(["a"], 3)).toBe(false);
    expect(atLimit(["a", "b"], 3)).toBe(true);
  });

  it("never stops a check without a known limit", () => {
    expect(atLimit(["a", "b", "c", "d"], 0)).toBe(false);
  });
});

describe("filtered", () => {
  const groups = [
    { label: "Collections" as const, names: ["col-ab12"] },
    { label: "Personal and working namespaces" as const, names: ["docs-public", "scratch"] },
  ];
  const titles = new Map([
    ["col-ab12", "Release Notes"],
    ["docs-public", "docs-public"],
    ["scratch", "scratch"],
  ]);

  it("keeps a match on the name or the title, case folded, and drops an emptied group", () => {
    expect(filtered(groups, "PUB", titles)).toEqual([
      { label: "Personal and working namespaces", names: ["docs-public"] },
    ]);
    expect(filtered(groups, "release", titles)).toEqual([{ label: "Collections", names: ["col-ab12"] }]);
  });

  it("keeps every group for an empty query", () => {
    expect(filtered(groups, "  ", titles)).toEqual(groups);
  });
});

describe("shownNames", () => {
  const names = ["a", "b", "c", "d", "e"];

  it("keeps the first names and counts the others left out", () => {
    expect(shownNames(names, new Set(), 2)).toEqual({ names: ["a", "b"], more: 3 });
    expect(shownNames(names, new Set(), 9)).toEqual({ names, more: 0 });
  });

  it("keeps every checked name besides the first others, in their order", () => {
    expect(shownNames(names, new Set(["d"]), 2)).toEqual({ names: ["a", "b", "d"], more: 2 });
    expect(shownNames(names, new Set(["a", "e"]), 1)).toEqual({ names: ["a", "b", "e"], more: 2 });
  });
});

describe("overLimit", () => {
  it("reads the limit of a refusal of too many namespaces", () => {
    const e = (detail: Record<string, unknown>) =>
      new ApiError({ status: 422, code: "VALIDATION_FAILED", message: "too many", detail });
    expect(overLimit(e({ reason: "namespaces_over_limit", limit: 16 }))).toBe(16);
    expect(overLimit(e({ reason: "default_namespaces_over_limit", limit: 16 }))).toBeNull();
    expect(overLimit(e({ reason: "namespaces_over_limit" }))).toBeNull();
    expect(overLimit(new Error("no"))).toBeNull();
  });
});
