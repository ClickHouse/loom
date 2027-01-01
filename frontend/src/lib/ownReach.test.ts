import { describe, expect, it } from "vitest";
import type { MyNamespaceEntry, WhoAmI } from "../api";
import { standardMemoryAccess } from "./ownReach";

// Whether a standard memory row opens on the claim alone ('claim'), needs a live grant
// ('grant'), or is unknown, which lifts no role limit the row had.

const standard: MyNamespaceEntry = {
  namespace: "team",
  role: "jwt",
  kind: "memory",
  restricted: false,
  status: "active",
  visibility: "private",
  description: "",
  joined_at: null,
  is_new: false,
};
// A platform admin who is an org admin of its own org, `ops`.
const platformOrgAdmin: WhoAmI = {
  authenticated: true,
  subject: "pat",
  org: "ops",
  roles: ["PLATFORM_ADMIN", "ORG_ADMIN"],
  reads_org: true,
  org_reach: true,
};
const orgAdmin: WhoAmI = { authenticated: true, subject: "ada", org: "dev", roles: ["ORG_ADMIN"] };

describe("standardMemoryAccess", () => {
  // Fails when an org admin's standing in its own org lifts a role limit in an org a platform
  // admin opened, where only a platform grant opens the row, or when a token the server reads
  // its org whole for no longer opens a standard row on its claim.
  it.each([
    ["a platform admin who administers its own org, in an org it opened", platformOrgAdmin, "acme", undefined],
    ["a platform admin who administers its own org, there", platformOrgAdmin, "ops", "claim"],
    [
      "an org_admin `*` claim without its own reach",
      { ...orgAdmin, namespaces: ["*"], reads_org: true, org_reach: false },
      "dev",
      "claim",
    ],
    [
      "an org admin's token not read past its claim",
      { ...orgAdmin, reads_org: false, org_reach: false },
      "dev",
      "grant",
    ],
  ])("%s", (_, who: WhoAmI, org, access) => {
    expect(standardMemoryAccess(org, who, standard)).toBe(access);
  });
});
