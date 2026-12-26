import { describe, expect, it } from "vitest";
import type { MyNamespaceEntry, WhoAmI } from "../api";
import {
  adminEverywhere,
  hasAdminClaim,
  hasOrgAdminClaim,
  hasPlatformAdminClaim,
  hasOwnReach,
  isNamespaceAdmin,
  publicGrantAllowed,
  readsOrg,
  wieldedRoles,
} from "./role";
import { canSeeReads, canUpdateNamespace, hasWriterClaim, holdsAdminGrant, restrictedMisses } from "./namespaceUpdate";

// Who sees the Admin drawer, and which claim each admin surface and /v1/admin/* route takes.

const viewerJwt: WhoAmI = {
  authenticated: true,
  subject: "v@example.com",
  org: "dev",
  roles: ["VIEWER"],
  namespaces: ["team-a"],
};
const writerJwt: WhoAmI = { ...viewerJwt, roles: ["WRITER"] };
const adminJwt: WhoAmI = { ...viewerJwt, roles: ["ADMIN"] };
const platform: WhoAmI = { ...viewerJwt, roles: ["PLATFORM_ADMIN"] };
// A scoped or delegated token, or a third-party client's session: it holds the role, and the
// server counts it as writer (`wielded_roles`).
const heldOnly: WhoAmI = { ...viewerJwt, roles: ["PLATFORM_ADMIN"], wielded_roles: ["WRITER"] };
const authOff: WhoAmI = { authenticated: false };

const row = (namespace: string, role: MyNamespaceEntry["role"], status?: "active" | "pending"): MyNamespaceEntry => ({
  namespace,
  role,
  status,
  visibility: "private",
  description: "",
  joined_at: null,
  is_new: false,
});

describe("hasAdminClaim (a flat ADMIN reaching registry ops on every namespace)", () => {
  it("is the JWT roles claim reaching ADMIN, case-insensitively", () => {
    expect(hasAdminClaim(adminJwt)).toBe(true);
    expect(hasAdminClaim(platform)).toBe(true);
    expect(hasAdminClaim({ ...viewerJwt, roles: ["org_admin"] })).toBe(true);
    expect(hasAdminClaim(writerJwt)).toBe(false);
    expect(hasAdminClaim(viewerJwt)).toBe(false);
    expect(hasAdminClaim(null)).toBe(false);
  });

  it("treats LOOM_AUTH_REQUIRED=false as the operator", () => {
    expect(hasAdminClaim(authOff)).toBe(true);
  });
});

describe("hasOrgAdminClaim (admin.users, ops.health, claim_release, org-wide audit / cost)", () => {
  it("is the JWT roles claim reaching ORG_ADMIN, case-insensitively", () => {
    expect(hasOrgAdminClaim({ ...viewerJwt, roles: ["ORG_ADMIN"] })).toBe(true);
    expect(hasOrgAdminClaim({ ...viewerJwt, roles: ["org_admin"] })).toBe(true);
    expect(hasOrgAdminClaim(platform)).toBe(true);
    expect(hasOrgAdminClaim({ ...viewerJwt, roles: ["platform_admin"] })).toBe(true);
  });

  it("an ADMIN claim, a lower claim or an unknown whoami does not reach it", () => {
    expect(hasOrgAdminClaim(adminJwt)).toBe(false);
    expect(hasOrgAdminClaim(writerJwt)).toBe(false);
    expect(hasOrgAdminClaim({ ...viewerJwt, roles: ["tenant_admin_viewer"] })).toBe(false);
    expect(hasOrgAdminClaim(null)).toBe(false);
  });

  it("treats LOOM_AUTH_REQUIRED=false as the operator", () => {
    expect(hasOrgAdminClaim(authOff)).toBe(true);
  });
});

describe("hasPlatformAdminClaim (/v1/admin/workers.status, /v1/admin/settings.*, Settings → Models & keys)", () => {
  it("is the JWT roles claim naming PLATFORM_ADMIN, case-insensitively", () => {
    expect(hasPlatformAdminClaim(platform)).toBe(true);
    expect(hasPlatformAdminClaim({ ...viewerJwt, roles: ["platform_admin"] })).toBe(true);
  });

  it("an ORG_ADMIN claim, a lower claim or an unknown whoami does not reach it", () => {
    expect(hasPlatformAdminClaim({ ...viewerJwt, roles: ["ORG_ADMIN"] })).toBe(false);
    expect(hasPlatformAdminClaim(adminJwt)).toBe(false);
    expect(hasPlatformAdminClaim(null)).toBe(false);
  });

  it("treats LOOM_AUTH_REQUIRED=false as the operator", () => {
    expect(hasPlatformAdminClaim(authOff)).toBe(true);
  });
});

describe("publicGrantAllowed (a grant to public: an admin of the target who is also an org admin)", () => {
  const orgAdmin: WhoAmI = { ...viewerJwt, roles: ["ORG_ADMIN"] };
  // The server's rule is the org-wide view (`authz.org_wide_admin`), which no token of `*`,
  // scoped token or delegated token holds.
  it.each([
    ["a platform admin, admin on the target", platform, true, true],
    ["a platform admin, not admin on the target", platform, false, true],
    ["an org admin, admin on the target", orgAdmin, true, true],
    ["an org admin, not admin on the target", orgAdmin, false, false],
    ["an org admin of org *, admin on the target", { ...orgAdmin, org: "*" }, true, false],
    ["a delegated org admin, admin on the target", { ...orgAdmin, delegated: true }, true, false],
    ["a scoped org admin, admin on the target", { ...orgAdmin, ns_roles: { "team-a": "admin" } }, true, false],
    ["an admin on the target with no org admin claim", adminJwt, true, false],
    ["a viewer", viewerJwt, false, false],
    ["a platform admin the token does not wield", heldOnly, true, false],
    ["the single user of a server with auth off", authOff, false, true],
    ["an unknown whoami", null, true, false],
  ] as const)("%s", (_case, whoami, adminOnTarget, allowed) => {
    expect(publicGrantAllowed(whoami, adminOnTarget)).toBe(allowed);
  });
});

describe("a platform_admin the token does not wield (whoami's wielded_roles)", () => {
  it("counts as writer in every claim check, as the server counts it", () => {
    expect(wieldedRoles(heldOnly)).toEqual(["WRITER"]);
    expect(hasPlatformAdminClaim(heldOnly)).toBe(false);
    expect(hasOrgAdminClaim(heldOnly)).toBe(false);
    expect(hasAdminClaim(heldOnly)).toBe(false);
    expect(hasWriterClaim(heldOnly)).toBe(true);
    expect(isNamespaceAdmin(heldOnly, [row("team-a", "writer")], "team-a")).toBe(false);
    expect(isNamespaceAdmin(heldOnly, [row("team-a", "admin")], "team-a")).toBe(true);
  });

  it("goes by the field over the minted roles", () => {
    expect(wieldedRoles({ ...platform, wielded_roles: ["PLATFORM_ADMIN"] })).toEqual(["PLATFORM_ADMIN"]);
    expect(hasPlatformAdminClaim({ ...viewerJwt, roles: ["WRITER"], wielded_roles: ["PLATFORM_ADMIN"] })).toBe(true);
  });

  it("reads the roles as minted from an older replica's whoami, which has no field", () => {
    expect(wieldedRoles(platform)).toEqual(["PLATFORM_ADMIN"]);
    expect(wieldedRoles({ ...viewerJwt, roles: ["ORG_ADMIN", "VIEWER"] })).toEqual(["ORG_ADMIN", "VIEWER"]);
    expect(wieldedRoles({})).toEqual([]);
    expect(hasPlatformAdminClaim(platform)).toBe(true);
    expect(hasOrgAdminClaim(platform)).toBe(true);
  });
});

describe("readsOrg and hasOwnReach (whoami's reads_org: the reach past the claim and grants)", () => {
  const orgAdmin: WhoAmI = { ...viewerJwt, roles: ["ORG_ADMIN"], reads_org: true };
  const star: WhoAmI = { ...viewerJwt, roles: ["ADMIN"], namespaces: ["*"], reads_org: true };
  it("takes the server's answer, whatever the roles say", () => {
    expect(readsOrg(orgAdmin)).toBe(true);
    expect(readsOrg(star)).toBe(true);
    // An org admin token of org `*` holds the role and administers no org.
    expect(readsOrg({ ...orgAdmin, org: "*", reads_org: false })).toBe(false);
    expect(readsOrg({ ...platform, reads_org: false })).toBe(false);
  });
  it("falls back to the platform admin role when an older replica sends no field", () => {
    expect(readsOrg(platform)).toBe(true);
    expect(readsOrg({ ...viewerJwt, roles: ["ORG_ADMIN"] })).toBe(false);
    expect(readsOrg(heldOnly)).toBe(false);
  });
  it("is never true with auth off", () => {
    expect(readsOrg(authOff)).toBe(false);
    expect(hasOwnReach(authOff)).toBe(false);
  });
  it("hasOwnReach: an org or platform admin's reach, not a `*` claim's", () => {
    expect(hasOwnReach(orgAdmin)).toBe(true);
    expect(hasOwnReach(platform)).toBe(true);
    expect(hasOwnReach(star)).toBe(false);
    expect(hasOwnReach({ ...orgAdmin, reads_org: false })).toBe(false);
  });
});

describe("canSeeReads (the Audit log's Reads tab)", () => {
  it("is an admin of any namespace of the org, not only the current one", () => {
    expect(canSeeReads(writerJwt, [row("team-a", "viewer"), row("team-b", "admin")])).toBe(true);
    expect(canSeeReads(writerJwt, [row("team-a", "writer")])).toBe(false);
    expect(canSeeReads(viewerJwt, [row("team-a", "admin", "pending")])).toBe(false);
  });

  it("is an org admin claim or auth off, and unknown grants leave it to the server", () => {
    const orgAdmin: WhoAmI = { ...viewerJwt, roles: ["ORG_ADMIN"] };
    expect(canSeeReads(orgAdmin, [])).toBe(true);
    expect(canSeeReads(platform, [])).toBe(true);
    expect(canSeeReads(authOff, [])).toBe(true);
    expect(canSeeReads(viewerJwt, null)).toBe(true);
    expect(canSeeReads(null, null)).toBe(false);
    expect(canSeeReads(heldOnly, [row("team-a", "writer")])).toBe(false);
  });
});

describe("isNamespaceAdmin (the Admin drawer)", () => {
  it("is false for a viewer or writer grant", () => {
    expect(isNamespaceAdmin(viewerJwt, [row("team-a", "viewer")], "team-a")).toBe(false);
    expect(isNamespaceAdmin(writerJwt, [row("team-a", "writer")], "team-a")).toBe(false);
  });

  it("is true for an admin grant on the current namespace only", () => {
    const mine = [row("team-a", "admin"), row("team-b", "viewer")];
    expect(isNamespaceAdmin(writerJwt, mine, "team-a")).toBe(true);
    expect(isNamespaceAdmin(writerJwt, mine, "team-b")).toBe(false);
    expect(isNamespaceAdmin(writerJwt, mine, "team-c")).toBe(false);
  });

  it("ignores a pending admin request and a JWT-claim-only namespace", () => {
    expect(isNamespaceAdmin(viewerJwt, [row("team-a", "admin", "pending")], "team-a")).toBe(false);
    expect(isNamespaceAdmin(viewerJwt, [row("team-a", "jwt")], "team-a")).toBe(false);
  });

  it("takes the role a scoped token holds there, as list_mine's token_role names it", () => {
    // A token scoped per namespace (`ns_roles`) carries no flat role.
    const scoped: WhoAmI = { ...viewerJwt, roles: [], ns_roles: { gated: "admin", "team-a": "viewer" } };
    const mine = [
      { ...row("gated", "jwt"), token_role: "admin" as const },
      { ...row("team-a", "admin"), token_role: "viewer" as const },
    ];
    expect(isNamespaceAdmin(scoped, mine, "gated")).toBe(true);
    // The person admins team-a; this token holds viewer there.
    expect(isNamespaceAdmin(scoped, mine, "team-a")).toBe(false);
    // An admin grant row without token_role is not the token's role there.
    expect(isNamespaceAdmin(scoped, [row("team-a", "admin")], "team-a")).toBe(false);
  });

  it("reads a delegated token's admin claim per namespace, as its creator's grants cap it", () => {
    const delegated: WhoAmI = { ...adminJwt, delegated: true };
    expect(adminEverywhere(delegated)).toBe(false);
    expect(adminEverywhere(adminJwt)).toBe(true);
    expect(isNamespaceAdmin(delegated, [{ ...row("team-a", "admin"), token_role: "admin" as const }], "team-a")).toBe(
      true,
    );
    expect(isNamespaceAdmin(delegated, [{ ...row("team-a", "admin"), token_role: "writer" as const }], "team-a")).toBe(
      false,
    );
    expect(isNamespaceAdmin(delegated, [row("team-a", "admin")], "team-a")).toBe(false);
    // The members dialog's rule: the claim alone does not open it, and nor does the
    // person's admin grant where the token acts as less.
    expect(holdsAdminGrant(delegated, undefined, null)).toBe(false);
    expect(holdsAdminGrant(delegated, { role: "admin", status: "active" }, "admin")).toBe(true);
    expect(holdsAdminGrant(delegated, { role: "admin", status: "active" }, "writer")).toBe(false);
    expect(holdsAdminGrant(delegated, { role: "admin", status: "active" }, null)).toBe(false);
  });

  it("is true on an admin claim regardless of grants", () => {
    expect(isNamespaceAdmin(adminJwt, [row("team-a", "viewer")], "team-a")).toBe(true);
    expect(isNamespaceAdmin(platform, [], "anything")).toBe(true);
    expect(isNamespaceAdmin(authOff, null, "local")).toBe(true);
  });

  it("treats an unknown grant list as unknown, not as no access", () => {
    expect(isNamespaceAdmin(writerJwt, null, "team-a")).toBe(true);
    expect(isNamespaceAdmin(null, null, "team-a")).toBe(false);
  });

  it("treats a scoped token's roles list_mine could not read as unknown, as an unread list", () => {
    const scoped: WhoAmI = { ...viewerJwt, roles: [], ns_roles: { "col-q3": "writer" } };
    const rows = () => [{ ...row("col-q3", "admin"), token_role: null }];
    const unread = Object.assign(rows(), { token_roles_read: false });
    expect(isNamespaceAdmin(scoped, unread, "col-q3")).toBe(true);
    expect(canSeeReads(scoped, unread)).toBe(true);
    // Read, the null is the gate's answer: the token holds no role there.
    const read = Object.assign(rows(), { token_roles_read: true });
    expect(isNamespaceAdmin(scoped, read, "col-q3")).toBe(false);
    expect(canSeeReads(scoped, read)).toBe(false);
    // A flat token's grant rows name its role, whatever the flag says.
    const flat = Object.assign([row("team-a", "writer")], { token_roles_read: false });
    expect(isNamespaceAdmin(writerJwt, flat, "team-a")).toBe(false);
    expect(canSeeReads(writerJwt, flat)).toBe(false);
  });
});

describe("holdsAdminGrant (grants.* from the namespace's own grant list)", () => {
  it("is an active admin grant or an admin claim, case-insensitively", () => {
    expect(holdsAdminGrant(writerJwt, { role: "admin", status: "active" }, null)).toBe(true);
    expect(holdsAdminGrant(writerJwt, { role: "admin", status: "pending" }, null)).toBe(false);
    expect(holdsAdminGrant(writerJwt, { role: "writer", status: "active" }, null)).toBe(false);
    expect(holdsAdminGrant(writerJwt, undefined, null)).toBe(false);
    expect(holdsAdminGrant({ ...viewerJwt, roles: ["org_admin"] }, undefined, null)).toBe(true);
    expect(holdsAdminGrant(authOff, undefined, null)).toBe(true);
  });

  it("takes a scoped token's own role there, which the grant list does not carry", () => {
    const scoped: WhoAmI = { ...viewerJwt, roles: [], ns_roles: { gated: "admin", "team-a": "viewer" } };
    // The person admins team-a; this token acts as viewer there.
    expect(holdsAdminGrant(scoped, { role: "admin", status: "active" }, "viewer")).toBe(false);
    expect(holdsAdminGrant(scoped, { role: "admin", status: "active" }, null)).toBe(false);
    // A namespace the token names at admin, with no grant row of the person's.
    expect(holdsAdminGrant(scoped, undefined, "admin")).toBe(true);
  });
});

describe("canUpdateNamespace (namespace.register's update path)", () => {
  const ownerRow = { classification: "standard" as const, completes_registration: true };

  it("admits the owner the server says completes the row, who holds no grant", () => {
    expect(canUpdateNamespace(writerJwt, [], { org: "dev", namespace: "team-a" }, ownerRow)).toBe(true);
    expect(isNamespaceAdmin(writerJwt, [], "team-a")).toBe(false);
  });

  it("refuses a caller the server does not say completes the row", () => {
    expect(
      canUpdateNamespace(
        writerJwt,
        [],
        { org: "dev", namespace: "team-a" },
        { ...ownerRow, completes_registration: false },
      ),
    ).toBe(false);
    expect(canUpdateNamespace(writerJwt, [], { org: "dev", namespace: "team-a" }, null)).toBe(false);
  });

  it("is true for a namespace admin whatever the row says", () => {
    expect(canUpdateNamespace(writerJwt, [row("team-a", "admin")], { org: "dev", namespace: "team-a" }, null)).toBe(
      true,
    );
    expect(canUpdateNamespace(authOff, null, { org: "dev", namespace: "local" }, null)).toBe(true);
  });
});

describe("canUpdateNamespace on a restricted row (the two-factor gate)", () => {
  const restricted = { classification: "restricted" as const, completes_registration: true };
  const namedAdmin: WhoAmI = { ...adminJwt, namespaces: ["team-a"] };

  it("admits a token that names the namespace, carries ADMIN and holds a direct admin grant", () => {
    expect(
      canUpdateNamespace(namedAdmin, [row("team-a", "admin")], { org: "dev", namespace: "team-a" }, restricted),
    ).toBe(true);
    expect(canUpdateNamespace(authOff, null, { org: "dev", namespace: "local" }, restricted)).toBe(true);
  });

  it("refuses the flat admin claim on a wildcard token, whatever the grants", () => {
    const wildcard: WhoAmI = { ...adminJwt, namespaces: ["*"] };
    expect(
      canUpdateNamespace(wildcard, [row("team-a", "admin")], { org: "dev", namespace: "team-a" }, restricted),
    ).toBe(false);
    expect(
      canUpdateNamespace(
        { ...namedAdmin, org: "*" },
        [row("team-a", "admin")],
        { org: "dev", namespace: "team-a" },
        restricted,
      ),
    ).toBe(false);
    expect(canUpdateNamespace(platform, [], { org: "dev", namespace: "team-a" }, restricted)).toBe(false);
  });

  it("refuses the auto-registered owner and an admin grant under a lower token role", () => {
    expect(canUpdateNamespace(writerJwt, [], { org: "dev", namespace: "team-a" }, restricted)).toBe(false);
    expect(
      canUpdateNamespace(writerJwt, [row("team-a", "admin")], { org: "dev", namespace: "team-a" }, restricted),
    ).toBe(false);
    expect(
      canUpdateNamespace(namedAdmin, [row("team-a", "viewer")], { org: "dev", namespace: "team-a" }, restricted),
    ).toBe(false);
  });

  it("refuses a token of another org, and names each part the gate misses", () => {
    expect(
      canUpdateNamespace(
        { ...namedAdmin, org: "acme" },
        [row("team-a", "admin")],
        { org: "dev", namespace: "team-a" },
        restricted,
      ),
    ).toBe(false);
    expect(
      restrictedMisses({ ...namedAdmin, org: "acme" }, [row("team-a", "admin")], { org: "dev", namespace: "team-a" }),
    ).toEqual(["org"]);
    expect(restrictedMisses(writerJwt, [], { org: "dev", namespace: "team-b" })).toEqual(["name", "claim", "grant"]);
    expect(restrictedMisses(namedAdmin, [row("team-a", "admin")], { org: "dev", namespace: "team-a" })).toEqual([]);
    // At WRITER a writer claim and a direct writer grant are enough; a viewer grant is not.
    const namedWriter: WhoAmI = { ...writerJwt, namespaces: ["team-a"] };
    const scope = { org: "dev", namespace: "team-a" };
    expect(restrictedMisses(namedWriter, [row("team-a", "writer")], scope, "writer")).toEqual([]);
    expect(restrictedMisses(namedWriter, [row("team-a", "viewer")], scope, "writer")).toEqual(["grant"]);
    expect(
      restrictedMisses({ ...viewerJwt, namespaces: ["team-a"] }, [row("team-a", "writer")], scope, "writer"),
    ).toEqual(["claim"]);
    // No flat roles: a per-namespace role the client cannot see, never a missing claim.
    expect(
      restrictedMisses({ ...namedAdmin, roles: [] }, [row("team-a", "admin")], { org: "dev", namespace: "team-a" }),
    ).toEqual(["unseen"]);
    expect(
      canUpdateNamespace(
        { ...namedAdmin, roles: [] },
        [row("team-a", "admin")],
        { org: "dev", namespace: "team-a" },
        restricted,
      ),
    ).toBe(false);
  });

  it("refuses an inherited, pending or unknown grant", () => {
    expect(
      canUpdateNamespace(
        namedAdmin,
        [{ ...row("team-a", "admin"), inherited: true }],
        { org: "dev", namespace: "team-a" },
        restricted,
      ),
    ).toBe(false);
    expect(
      canUpdateNamespace(
        namedAdmin,
        [row("team-a", "admin", "pending")],
        { org: "dev", namespace: "team-a" },
        restricted,
      ),
    ).toBe(false);
    expect(canUpdateNamespace(namedAdmin, null, { org: "dev", namespace: "team-a" }, restricted)).toBe(false);
    expect(canUpdateNamespace(null, null, { org: "dev", namespace: "team-a" }, restricted)).toBe(false);
  });

  it("leaves a standard or unclassified row on the ordinary rule", () => {
    const wildcard: WhoAmI = { ...adminJwt, namespaces: ["*"] };
    expect(
      canUpdateNamespace(
        wildcard,
        [],
        { org: "dev", namespace: "team-a" },
        { ...restricted, classification: "standard" },
      ),
    ).toBe(true);
    expect(
      canUpdateNamespace(
        wildcard,
        [],
        { org: "dev", namespace: "team-a" },
        { ...restricted, classification: undefined },
      ),
    ).toBe(true);
  });
});
