import { describe, expect, it } from "vitest";
import type { NamespaceInfo, WhoAmI } from "../../api";
import { fieldServed, orgAdminFieldsShown, readOnlySections, tabsShown, type SettingsSubject } from "./tabs";

const NAMESPACE: SettingsSubject = { kind: "namespace", org: "dev", namespace: "team" };
const COLLECTION: SettingsSubject = { kind: "collection", org: "dev", collection: "c1", address: "col-c1" };
const who = (roles: string[]): WhoAmI => ({ authenticated: true, subject: "me@example.com", org: "dev", roles });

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

  // Fails when a token the server refuses the fields to sees them: `_require_org_admin` asks an
  // org admin's own reach over the subject's org (whoami's `org_reach`), which no platform
  // admin, third-party client's session or token of another org holds.
  it.each([
    ["an org admin's own token", { ...who(["org_admin"]), org_reach: true }, "dev", true],
    ["a platform admin", who(["platform_admin"]), "dev", false],
    ["an org admin's third-party session", { ...who(["org_admin"]), org_reach: false }, "dev", false],
    ["an org admin of another org", { ...who(["org_admin"]), org_reach: true }, "acme", false],
    ["a namespace admin", who(["admin"]), "dev", false],
    ["sign-in off", { authenticated: false }, "dev", true],
  ])("show the org admin's fields as the server admits them: %s", (_, whoami: WhoAmI, org, shown) => {
    expect(orgAdminFieldsShown(whoami, org)).toBe(shown);
  });

  it("show no org admin's field before whoami is read", () => {
    expect(orgAdminFieldsShown(null, "dev")).toBe(false);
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
