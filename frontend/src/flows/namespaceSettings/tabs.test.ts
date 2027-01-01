import { describe, expect, it } from "vitest";
import type { NamespaceInfo } from "../../api";
import { fieldServed, readOnlySections, tabsShown, type SettingsSubject } from "./tabs";

const NAMESPACE: SettingsSubject = { kind: "namespace", org: "dev", namespace: "team" };
const COLLECTION: SettingsSubject = { kind: "collection", org: "dev", collection: "c1", address: "col-c1" };

describe("the settings' tabs", () => {
  it.each([NAMESPACE, COLLECTION])("are all four for a manager of a %j, and none below", (subject) => {
    expect(tabsShown(subject, true)).toEqual(["general", "answers", "governance", "vector_search"]);
    expect(tabsShown(subject, false)).toEqual([]);
  });

  // Fails when a caller below admin gets no section, or the admin gets a read-only one.
  it.each([NAMESPACE, COLLECTION])("stack General and Vector search read-only below admin: %j", (subject) => {
    expect(readOnlySections(subject, false)).toEqual(["general", "vector_search"]);
    expect(readOnlySections(subject, true)).toEqual([]);
  });

  // Fails when a field an older server left out reads as served, or a null value as absent.
  it("read a field as served only when the answer carries it", () => {
    const answer = { namespace: "team", join_policy: undefined, capture_generation_io: null } as Partial<NamespaceInfo>;
    expect(fieldServed(answer, "namespace")).toBe(true);
    expect(fieldServed(answer, "capture_generation_io")).toBe(true);
    expect(fieldServed(answer, "join_policy")).toBe(true);
    expect(fieldServed(answer, "visibility")).toBe(false);
    expect(fieldServed<Partial<NamespaceInfo>>(null, "namespace")).toBe(false);
  });
});
