import { describe, expect, it, vi } from "vitest";
import { getNamespace, listOrgNamespaces, type MyNamespaceEntry, type WhoAmI } from "../api";
import { reachAtBoot, reachOrg, standardMemoryAccess } from "./ownReach";
import { invalidateShared } from "./sharedReads";
import { useStore } from "./state";

vi.mock("../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api")>()),
  getNamespace: vi.fn(async () => null),
  listOrgNamespaces: vi.fn(async () => ({ rows: [], truncated: false })),
}));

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

describe("reachOrg and reachAtBoot", () => {
  // Fails when either asks namespace.list or namespace.get on the reach the token holds in its
  // own org for an org a platform admin opened, where the server refuses it.
  it.each([
    ["an org it opened", "acme", false],
    ["its own org", "ops", true],
  ])("ask the server for a platform admin who administers its own org only there: %s", async (_, org, asks) => {
    const saved = useStore.getState();
    useStore.setState({ whoami: platformOrgAdmin, myNamespaces: [] });
    const list = vi.mocked(listOrgNamespaces).mockClear();
    const get = vi.mocked(getNamespace).mockClear();
    try {
      await reachOrg(org);
      await reachAtBoot(org, "team", null);
      expect(list.mock.calls.map(([o]) => o)).toEqual(asks ? [org] : []);
      expect(get.mock.calls.map(([id]) => `${id.org}/${id.namespace}`)).toEqual(asks ? [`${org}/team`] : []);
    } finally {
      invalidateShared();
      useStore.setState(saved);
    }
  });
});
