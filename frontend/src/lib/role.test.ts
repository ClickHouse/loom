import { describe, expect, it } from "vitest";
import type { MyNamespaceEntry, WhoAmI } from "../api";
import {
  adminEverywhere,
  adminOn,
  administersOrgOf,
  hasAdminClaim,
  hasOrgAdminClaim,
  hasPlatformAdminClaim,
  heldRole,
  isNamespaceAdmin,
  readsEveryNamespace,
  readsEveryNamespaceOf,
  readsOrg,
  readsOrgOf,
  wieldedRoles,
} from "./role";
import {
  canSeeReads,
  canUpdateNamespace,
  claimGap,
  hasWriterClaim,
  holdsAdminGrant,
  holdsOrgAdmin,
  orgWideAdmin,
  readsOrgWhole,
  restrictedMisses,
} from "./namespaceUpdate";
import { publicGrantAllowed } from "./publicGrantGate";
import { roleOnNamespace } from "./namespaceRole";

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
// A scoped or delegated token, or a third-party client's session: it holds the role beside
// a sign-in's member role, and the server counts the member role alone (`wielded_roles`).
const heldOnly: WhoAmI = { ...viewerJwt, roles: ["WRITER", "PLATFORM_ADMIN"], wielded_roles: ["WRITER"] };
const authOff: WhoAmI = { authenticated: false };
// The two admin claims the server admits past what the token names (whoami's `reads_org`):
// an org admin's own reach (whoami's `org_reach`), and a flat `*` claim.
const orgAdmin: WhoAmI = { ...viewerJwt, roles: ["ORG_ADMIN"], reads_org: true, org_reach: true };
const starAdmin: WhoAmI = { ...adminJwt, namespaces: ["*"], reads_org: true };
// A platform admin who is an org admin of its own org, `ops`, which it may leave for an org it
// opens from Admin → Orgs.
const platformOrgAdmin: WhoAmI = { ...orgAdmin, org: "ops", roles: ["PLATFORM_ADMIN", "ORG_ADMIN"] };

const row = (namespace: string, role: MyNamespaceEntry["role"], status?: "active" | "pending"): MyNamespaceEntry => ({
  namespace,
  role,
  status,
  visibility: "private",
  description: "",
  joined_at: null,
  is_new: false,
});
// list_mine's rows with what it says beside them: `true` when the gate answered the token's
// own role on each row it is asked on, `false` when it could not.
const listed = (rows: MyNamespaceEntry[], token_roles_read: boolean) => Object.assign(rows, { token_roles_read });

describe("hasAdminClaim (a flat ADMIN reaching registry ops on every namespace)", () => {
  it("is the JWT roles claim reaching ADMIN, case-insensitively", () => {
    expect(hasAdminClaim(adminJwt)).toBe(true);
    expect(hasAdminClaim({ ...viewerJwt, roles: ["org_admin"] })).toBe(true);
    expect(hasAdminClaim(writerJwt)).toBe(false);
    expect(hasAdminClaim(viewerJwt)).toBe(false);
    expect(hasAdminClaim(null)).toBe(false);
  });

  it("is never the platform admin role, an operations role that is no tenant role", () => {
    expect(hasAdminClaim(platform)).toBe(false);
  });

  it("treats LOOM_AUTH_REQUIRED=false as the operator", () => {
    expect(hasAdminClaim(authOff)).toBe(true);
  });
});

describe("hasOrgAdminClaim (admin.users, ops.health, claim_release)", () => {
  it("is the JWT roles claim reaching ORG_ADMIN, case-insensitively", () => {
    expect(hasOrgAdminClaim({ ...viewerJwt, roles: ["ORG_ADMIN"] })).toBe(true);
    expect(hasOrgAdminClaim({ ...viewerJwt, roles: ["org_admin"] })).toBe(true);
  });

  it("an ADMIN claim, a lower claim, the platform role or an unknown whoami does not reach it", () => {
    expect(hasOrgAdminClaim(platform)).toBe(false);
    expect(hasOrgAdminClaim({ ...viewerJwt, roles: ["platform_admin"] })).toBe(false);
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
  const orgAdmin: WhoAmI = { ...viewerJwt, roles: ["ORG_ADMIN"], org_reach: true };
  // The server's rule is the org-wide view (`authz.org_reach`), which whoami answers as
  // `org_reach`: no token of `*`, scoped or delegated token, third-party client's session or
  // platform admin's claim holds it.
  const noReach = { ...orgAdmin, org_reach: false };
  it.each([
    ["a platform admin, admin on the target", platform, true, false],
    ["a platform admin, not admin on the target", platform, false, false],
    ["an org admin, admin on the target", orgAdmin, true, true],
    ["an org admin, not admin on the target", orgAdmin, false, false],
    // The org-wide view is of the token's own org: an org admin who opened another org
    // holds none there.
    ["an org admin of another org, admin on the target", { ...orgAdmin, org: "ops" }, true, false],
    ["an org admin of org *, admin on the target", { ...noReach, org: "*" }, true, false],
    ["a delegated org admin, admin on the target", { ...noReach, delegated: true }, true, false],
    ["a scoped org admin, admin on the target", { ...noReach, ns_roles: { "team-a": "admin" } }, true, false],
    ["an org admin's third-party session, admin on the target", noReach, true, false],
    ["an admin on the target with no org admin claim", adminJwt, true, false],
    ["a viewer", viewerJwt, false, false],
    ["a platform admin the token does not wield", heldOnly, true, false],
    ["the single user of a server with auth off", authOff, true, true],
    ["an unknown whoami", null, true, false],
  ] as const)("%s", (_case, whoami, adminOnTarget, allowed) => {
    expect(publicGrantAllowed(whoami, "dev", adminOnTarget)).toBe(allowed);
  });
});

describe("a platform_admin the token does not wield (whoami's wielded_roles)", () => {
  it("counts for nothing in every claim check, as the server counts it", () => {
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
    expect(hasOrgAdminClaim(platform)).toBe(false);
  });
});

describe("readsOrg(Of) (whoami's reads_org: the reach past the claim and grants)", () => {
  it("takes the server's answer, whatever the roles say", () => {
    expect(readsOrg(orgAdmin)).toBe(true);
    expect(readsOrg(starAdmin)).toBe(true);
    // An org admin token of org `*` holds the role and administers no org.
    expect(readsOrg({ ...orgAdmin, org: "*", reads_org: false })).toBe(false);
    expect(readsOrg({ ...platform, reads_org: false })).toBe(false);
  });
  it("is false when the server sends no field, whatever the roles say", () => {
    expect(readsOrg(platform)).toBe(false);
    expect(readsOrg({ ...viewerJwt, roles: ["ORG_ADMIN"] })).toBe(false);
    expect(readsOrg(heldOnly)).toBe(false);
  });
  it("is never true with auth off", () => {
    expect(readsOrg(authOff)).toBe(false);
  });
  // Fails when a link or saved pick in an org a platform admin opened reads namespace.get on
  // the reach the token holds in its own org.
  it.each([
    ["an org admin in its org", orgAdmin, "dev", true],
    ["a `*` claim in its org", starAdmin, "dev", true],
    ["a platform admin who administers its own org, there", platformOrgAdmin, "ops", true],
    ["a platform admin who administers its own org, in an org it opened", platformOrgAdmin, "acme", false],
    ["sign-in off", authOff, "dev", false],
    ["no whoami yet", null, "dev", false],
  ])("readsOrgOf: %s", (_, whoami: WhoAmI | null, org, reaches) => {
    expect(readsOrgOf(whoami, org)).toBe(reaches);
  });
});

describe("readsEveryNamespace(Of) (context.reads_every_namespace in the token's org)", () => {
  // Fails when the picker or Browse asks namespace.list for a token it refuses, or drops the
  // org's list for an org_admin claim the server reads the org whole for.
  const starOrgAdmin: WhoAmI = { ...orgAdmin, namespaces: ["*"], org_reach: false };

  it.each([
    ["an org admin's own reach", orgAdmin, true],
    ["an org_admin `*` claim without its own reach", starOrgAdmin, true],
    ["an admin `*` claim", starAdmin, false],
    ["a platform admin", { ...platform, reads_org: true }, false],
    [
      "an org admin's delegated, scoped or third-party token",
      { ...orgAdmin, reads_org: false, org_reach: false },
      false,
    ],
    ["sign-in off", authOff, false],
    ["no whoami yet", null, false],
  ])("readsEveryNamespace: %s", (_, whoami: WhoAmI | null, lists) => {
    expect(readsEveryNamespace(whoami)).toBe(lists);
  });

  it.each([
    ["an org admin in its org", orgAdmin, "dev", true],
    ["an org admin in another org", orgAdmin, "acme", false],
    ["a platform admin who administers its own org, there", platformOrgAdmin, "ops", true],
    ["a platform admin who administers its own org, in an org it opened", platformOrgAdmin, "acme", false],
    ["an org_admin `*` claim without its own reach, in its org", starOrgAdmin, "dev", true],
    ["sign-in off", authOff, "dev", false],
    ["no whoami yet", null, "dev", false],
  ])("readsEveryNamespaceOf: %s", (_, whoami: WhoAmI | null, org, lists) => {
    expect(readsEveryNamespaceOf(whoami, org)).toBe(lists);
  });
});

describe("canSeeReads (the Audit log's Reads tab)", () => {
  it("is an admin of any namespace of the org, not only the current one", () => {
    expect(canSeeReads(writerJwt, [row("team-a", "viewer"), row("team-b", "admin")])).toBe(true);
    expect(canSeeReads(writerJwt, [row("team-a", "writer")])).toBe(false);
    expect(canSeeReads(viewerJwt, [row("team-a", "admin", "pending")])).toBe(false);
  });

  it("is an org admin claim or auth off, and unknown grants leave it to the server", () => {
    // The claim alone, as an older replica's whoami carries it: without `reads_org`.
    expect(canSeeReads({ ...viewerJwt, roles: ["ORG_ADMIN"] }, [])).toBe(true);
    expect(canSeeReads(platform, [])).toBe(false);
    expect(canSeeReads(authOff, [])).toBe(true);
    expect(canSeeReads(viewerJwt, null)).toBe(true);
    expect(canSeeReads(null, null)).toBe(false);
    expect(canSeeReads(heldOnly, [row("team-a", "writer")])).toBe(false);
  });
});

describe("adminEverywhere (an admin claim on a token the server admits past its claim)", () => {
  it("is false for a flat admin claim over named namespaces, and true where whoami says reads_org", () => {
    expect(adminEverywhere(adminJwt)).toBe(false);
    expect(adminEverywhere({ ...adminJwt, reads_org: false })).toBe(false);
    expect(adminEverywhere(starAdmin)).toBe(true);
    expect(adminEverywhere(orgAdmin)).toBe(true);
  });

  it("is false for a `*` claim below admin, which reads the org at its own role", () => {
    expect(adminEverywhere({ ...viewerJwt, namespaces: ["*"], reads_org: true })).toBe(false);
    expect(adminEverywhere({ ...writerJwt, namespaces: ["*"], reads_org: true })).toBe(false);
  });

  it("is true with auth off, and false for an unknown whoami", () => {
    expect(adminEverywhere(authOff)).toBe(true);
    expect(adminEverywhere(null)).toBe(false);
  });

  it("is false for a platform admin claim, which reaches no namespace", () => {
    expect(adminEverywhere(platform)).toBe(false);
    expect(adminEverywhere({ ...platform, reads_org: true })).toBe(false);
    expect(adminEverywhere(heldOnly)).toBe(false);
  });

  it("reads an org admin or `*` admin claim per namespace on an older replica's whoami, which has no reads_org", () => {
    expect(adminEverywhere({ ...viewerJwt, roles: ["ORG_ADMIN"] })).toBe(false);
    expect(adminEverywhere({ ...adminJwt, namespaces: ["*"] })).toBe(false);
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
    const mine = listed(
      [
        { ...row("gated", "jwt"), token_role: "admin" as const },
        { ...row("team-a", "admin"), token_role: "viewer" as const },
      ],
      true,
    );
    expect(isNamespaceAdmin(scoped, mine, "gated")).toBe(true);
    // The person admins team-a; this token holds viewer there.
    expect(isNamespaceAdmin(scoped, mine, "team-a")).toBe(false);
    // An admin grant row the gate answered with no token_role: the token holds no role there.
    expect(isNamespaceAdmin(scoped, listed([row("team-a", "admin")], true), "team-a")).toBe(false);
  });

  it("reads a delegated token's admin claim per namespace, as its creator's grants cap it", () => {
    const delegated: WhoAmI = { ...starAdmin, delegated: true };
    expect(adminEverywhere(delegated)).toBe(false);
    expect(adminEverywhere(starAdmin)).toBe(true);
    const answered = (token_role: "admin" | "writer" | null) =>
      listed([{ ...row("team-a", "admin"), token_role }], true);
    expect(isNamespaceAdmin(delegated, answered("admin"), "team-a")).toBe(true);
    expect(isNamespaceAdmin(delegated, answered("writer"), "team-a")).toBe(false);
    expect(isNamespaceAdmin(delegated, answered(null), "team-a")).toBe(false);
    // The members dialog's rule: the claim alone does not open it, and nor does the
    // person's admin grant where the token acts as less.
    expect(holdsAdminGrant(delegated, undefined, null, "team-a")).toBe(false);
    expect(holdsAdminGrant(delegated, { role: "admin", status: "active" }, "admin", "team-a")).toBe(true);
    expect(holdsAdminGrant(delegated, { role: "admin", status: "active" }, "writer", "team-a")).toBe(false);
    expect(holdsAdminGrant(delegated, { role: "admin", status: "active" }, "none", "team-a")).toBe(false);
    expect(holdsAdminGrant(delegated, { role: "admin", status: "active" }, null, "team-a")).toBe(false);
  });

  it("is true on an admin claim the server admits past its claim, regardless of grants", () => {
    expect(isNamespaceAdmin(starAdmin, [row("team-a", "viewer")], "team-a")).toBe(true);
    expect(isNamespaceAdmin(orgAdmin, [], "anything")).toBe(true);
    expect(isNamespaceAdmin(platform, [], "anything")).toBe(false);
    expect(isNamespaceAdmin(authOff, null, "local")).toBe(true);
  });

  it("reads a flat admin claim over named namespaces from the namespace's row", () => {
    // The gate caps the claim at the grant held there.
    expect(isNamespaceAdmin(adminJwt, [row("team-a", "viewer")], "team-a")).toBe(false);
    expect(isNamespaceAdmin(adminJwt, [row("team-a", "admin")], "team-a")).toBe(true);
    // A claim-only row: the gate's answer where it gave one, else the flat claim.
    expect(isNamespaceAdmin(adminJwt, [{ ...row("team-a", "jwt"), token_role: "admin" as const }], "team-a")).toBe(
      true,
    );
    expect(isNamespaceAdmin(adminJwt, [row("team-a", "jwt")], "team-a")).toBe(true);
    // No row there: not known to be admin.
    expect(isNamespaceAdmin(adminJwt, [row("team-a", "jwt")], "team-b")).toBe(false);
    expect(canSeeReads(adminJwt, [row("team-a", "jwt")])).toBe(true);
    expect(canSeeReads(adminJwt, [row("team-a", "viewer")])).toBe(false);
  });

  it("reads a claim-only row the gate answered with no role as no role, not as the flat claim", () => {
    // A restricted namespace the token names, with no direct grant of its subject: list_mine
    // answers its `jwt` row with no `token_role`, in a list that read the token's roles.
    const sealed = () => [{ ...row("team-a", "jwt", "active"), token_role: null }];
    expect(isNamespaceAdmin(adminJwt, listed(sealed(), true), "team-a")).toBe(false);
    expect(canSeeReads(adminJwt, listed(sealed(), true))).toBe(false);
    const held = roleOnNamespace(adminJwt, listed(sealed(), true), "team-a");
    expect(holdsAdminGrant(adminJwt, undefined, held, "team-a")).toBe(false);
    expect(holdsAdminGrant(adminJwt, { role: "jwt" }, held, "team-a")).toBe(false);
    // A list that could not read the roles, or an older replica's without the flag, says
    // nothing there: the flat claim stands, as the claim reaches the namespace.
    expect(isNamespaceAdmin(adminJwt, listed(sealed(), false), "team-a")).toBe(true);
    expect(isNamespaceAdmin(adminJwt, sealed(), "team-a")).toBe(true);
  });

  it("caps a `*` admin claim at the grant held on a namespace the token also names", () => {
    // `authz.claim_cap`: the token names team-a, where its subject holds a viewer grant.
    const starNamed: WhoAmI = { ...starAdmin, namespaces: ["*", "team-a"] };
    const mine = listed([row("team-a", "viewer", "active")], true);
    expect(adminEverywhere(starNamed)).toBe(true);
    expect(adminOn(starNamed, "team-a")).toBe(false);
    expect(adminOn(starNamed, "team-b")).toBe(true);
    expect(isNamespaceAdmin(starNamed, mine, "team-a")).toBe(false);
    expect(isNamespaceAdmin(starNamed, mine, "team-b")).toBe(true);
    expect(holdsAdminGrant(starNamed, { role: "viewer", status: "active" }, "viewer", "team-a")).toBe(false);
    expect(holdsAdminGrant(starNamed, undefined, "admin", "team-b")).toBe(true);
    // An admin grant there, or no row of its subject (the gate's answer on the `jwt` row).
    expect(isNamespaceAdmin(starNamed, listed([row("team-a", "admin", "active")], true), "team-a")).toBe(true);
    const claimOnly = listed([{ ...row("team-a", "jwt", "active"), token_role: "admin" as const }], true);
    expect(isNamespaceAdmin(starNamed, claimOnly, "team-a")).toBe(true);
    // An org admin's own reach is capped by no grant row; a platform admin's claim has none.
    expect(adminOn({ ...orgAdmin, namespaces: ["team-a"] }, "team-a")).toBe(true);
    expect(adminOn({ ...platform, namespaces: ["team-a"] }, "team-a")).toBe(false);
    expect(adminOn(authOff, "local")).toBe(true);
    expect(adminOn(null, "team-a")).toBe(false);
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
    // An older replica's list says nothing of the token's roles: unknown, as an unread one.
    expect(isNamespaceAdmin(scoped, rows(), "col-q3")).toBe(true);
    expect(canSeeReads(scoped, rows())).toBe(true);
    expect(isNamespaceAdmin(scoped, [row("col-q3", "admin")], "col-q3")).toBe(true);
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

describe("the role read on a row the gate answered (heldRole)", () => {
  // A namespace the token names, where its subject holds no direct grant: list_mine answers
  // a claim-only `jwt` row, in a list that read the token's roles.
  const named = (who: WhoAmI): WhoAmI => ({ ...who, namespaces: ["sealed"] });
  const answered = (token_role: "admin" | null) => listed([{ ...row("sealed", "jwt", "active"), token_role }], true);

  // Fails if an org admin's reach is read over the gate's answer of no role, as on a
  // restricted namespace its token names with no direct admin grant there.
  it("reads no role where the gate answered none, under an org admin", () => {
    for (const who of [named(orgAdmin)]) {
      expect(adminOn(who, "sealed")).toBe(true);
      expect(roleOnNamespace(who, answered(null), "sealed")).toBe("none");
      expect(isNamespaceAdmin(who, answered(null), "sealed")).toBe(false);
      expect(heldRole(who, answered(null), "sealed")).toBe("none");
    }
  });

  // Pins the standard-namespace twin, where the gate answers admin on the same row.
  it("reads admin where the gate answered admin on the same row", () => {
    for (const who of [named(orgAdmin), named(platform)]) {
      expect(roleOnNamespace(who, answered("admin"), "sealed")).toBe("admin");
      expect(isNamespaceAdmin(who, answered("admin"), "sealed")).toBe(true);
    }
  });

  // Pins what the gate was not asked about: a list that did not read the roles, a row the
  // tab added, a direct grant row and no row leave the reach to decide; passes before this
  // change.
  it("goes by the reach where the row carries no answer of the gate", () => {
    const who = named(orgAdmin);
    const unread = listed([{ ...row("sealed", "jwt", "active"), token_role: null }], false);
    expect(roleOnNamespace(who, unread, "sealed")).toBe("admin");
    const added = listed([{ ...row("sealed", "jwt", "active"), added: true }], true);
    expect(roleOnNamespace(who, added, "sealed")).toBe("admin");
    expect(roleOnNamespace(who, listed([row("sealed", "viewer", "active")], true), "sealed")).toBe("admin");
    expect(roleOnNamespace(who, listed([], true), "sealed")).toBe("admin");
    expect(roleOnNamespace(who, null, "sealed")).toBe("admin");
    // Below the reach, the row's role, and nothing with no row.
    expect(roleOnNamespace(writerJwt, listed([row("team-a", "viewer", "active")], true), "team-a")).toBe("viewer");
    expect(roleOnNamespace(writerJwt, listed([], true), "team-a")).toBeNull();
    expect(roleOnNamespace(writerJwt, null, "team-a")).toBeNull();
  });
});

describe("adminOn on a collection (reached only through grants)", () => {
  // Fails if a claim or an org admin's own reach is read as admin on a collection, which
  // the gate opens to a grant alone.
  it("is no claim's: not a `*` admin claim's, an org admin's or a platform admin's", () => {
    expect(adminOn(starAdmin, "col-q3")).toBe(false);
    expect(adminOn(orgAdmin, "col-q3")).toBe(false);
    expect(adminOn(heldOnly, "col-q3")).toBe(false);
    expect(adminOn(platform, "col-q3")).toBe(false);
    expect(adminOn(authOff, "col-q3")).toBe(true);
  });

  it("leaves the role there to the row a grant gives", () => {
    const viewer = listed([row("col-q3", "viewer", "active")], true);
    for (const who of [starAdmin, orgAdmin]) {
      expect(roleOnNamespace(who, viewer, "col-q3")).toBe("viewer");
      expect(isNamespaceAdmin(who, viewer, "col-q3")).toBe(false);
      expect(roleOnNamespace(who, listed([], true), "col-q3")).toBeNull();
      expect(isNamespaceAdmin(who, listed([], true), "col-q3")).toBe(false);
      expect(roleOnNamespace(who, null, "col-q3")).toBeNull();
      expect(holdsAdminGrant(who, undefined, null, "col-q3")).toBe(false);
      expect(holdsAdminGrant(who, { role: "admin", status: "active" }, null, "col-q3")).toBe(true);
      // A namespace of the same org is the claim's as before.
      expect(roleOnNamespace(who, listed([], true), "team-b")).toBe("admin");
    }
    expect(roleOnNamespace(platform, listed([], true), "col-q3")).toBeNull();
    expect(roleOnNamespace(authOff, null, "col-q3")).toBe("admin");
  });
});

describe("the role read with no rows (an admin claim's role where none are read)", () => {
  // Pins what a page with no rows for a namespace passes to `canCall` or `canCallPage`.
  it("is admin for a claim that reaches the namespace, and unknown otherwise", () => {
    expect(roleOnNamespace(starAdmin, null, "team-b")).toBe("admin");
    expect(roleOnNamespace(orgAdmin, null, "team-b")).toBe("admin");
    expect(roleOnNamespace(authOff, null, "team-b")).toBe("admin");
    // A flat admin claim over named namespaces, a lower claim and no whoami give none.
    expect(roleOnNamespace(adminJwt, null, "team-a")).toBeNull();
    expect(roleOnNamespace(writerJwt, null, "team-a")).toBeNull();
    expect(roleOnNamespace(null, null, "team-a")).toBeNull();
    // A `*` admin claim on a namespace its token also names is capped at the grant there.
    expect(roleOnNamespace({ ...starAdmin, namespaces: ["*", "team-a"] }, null, "team-a")).toBeNull();
    // No namespace is no role, whatever the claim.
    expect(roleOnNamespace(starAdmin, null, "")).toBeNull();
  });
});

describe("holdsAdminGrant (grants.* from the namespace's own grant list)", () => {
  it("is an active admin grant or an admin claim, case-insensitively", () => {
    expect(holdsAdminGrant(writerJwt, { role: "admin", status: "active" }, null, "team-a")).toBe(true);
    expect(holdsAdminGrant(writerJwt, { role: "admin", status: "pending" }, null, "team-a")).toBe(false);
    expect(holdsAdminGrant(writerJwt, { role: "writer", status: "active" }, null, "team-a")).toBe(false);
    expect(holdsAdminGrant(writerJwt, undefined, null, "team-a")).toBe(false);
    expect(holdsAdminGrant(orgAdmin, undefined, null, "team-a")).toBe(true);
    expect(holdsAdminGrant(authOff, undefined, null, "team-a")).toBe(true);
  });

  it("counts a flat admin claim with no grant row there only where list_mine reads it as admin", () => {
    // The token names the namespace and its subject holds no row there: the claim stands.
    expect(holdsAdminGrant(adminJwt, undefined, "admin", "team-a")).toBe(true);
    // A namespace it does not name, or roles not read yet.
    expect(holdsAdminGrant(adminJwt, undefined, null, "team-a")).toBe(false);
    // A grant row there caps the claim.
    expect(holdsAdminGrant(adminJwt, { role: "viewer", status: "active" }, "viewer", "team-a")).toBe(false);
    // So does one the grant list read after list_mine: the older role counts for nothing.
    expect(holdsAdminGrant(adminJwt, { role: "viewer", status: "active" }, "admin", "team-a")).toBe(false);
    expect(holdsAdminGrant(adminJwt, { role: "admin", status: "pending" }, "admin", "team-a")).toBe(false);
    // list_mine's claim-only row is no grant.
    expect(holdsAdminGrant(adminJwt, { role: "jwt" }, "admin", "team-a")).toBe(true);
    // Below an admin claim, the grant list the screen read decides.
    expect(holdsAdminGrant(writerJwt, undefined, "admin", "team-a")).toBe(false);
  });

  it("says why a flat admin claim's role there is not known, where its claim alone decides", () => {
    const read = (rows: MyNamespaceEntry[] | null, loading = false) => ({ role: null, loading, rows });
    expect(claimGap(adminJwt, undefined, read(null, true), "team-a")).toBe(
      "Your role on this namespace is still loading.",
    );
    expect(claimGap(adminJwt, undefined, read(null), "team-a")).toBe("Couldn't check your access to team-a.");
    expect(claimGap(adminJwt, { role: "jwt" }, read(null), "team-a", "api @ main")).toBe(
      "Couldn't check your access to api @ main.",
    );
    // A `*` claim an older replica's whoami carries without `reads_org`: the server decides.
    expect(claimGap({ ...adminJwt, namespaces: ["*"] }, undefined, read([]), "team-a")).toBe(
      "The server decides this token's access to team-a; it does not show here.",
    );
    // list_mine read and no row there: the claim does not reach it, which is no gap.
    expect(claimGap(adminJwt, undefined, read([]), "team-b")).toBeNull();
    // A grant row of the subject's decides, read or not; so does the grant list below an
    // admin claim, and a scoped token's line is its own.
    expect(claimGap(adminJwt, { role: "viewer" }, read(null), "team-a")).toBeNull();
    expect(claimGap(writerJwt, undefined, read(null), "team-a")).toBeNull();
    expect(claimGap({ ...adminJwt, ns_roles: { "team-a": "admin" } }, undefined, read(null), "team-a")).toBeNull();
  });

  it("takes a scoped token's own role there, which the grant list does not carry", () => {
    const scoped: WhoAmI = { ...viewerJwt, roles: [], ns_roles: { gated: "admin", "team-a": "viewer" } };
    // The person admins team-a; this token acts as viewer there.
    expect(holdsAdminGrant(scoped, { role: "admin", status: "active" }, "viewer", "team-a")).toBe(false);
    expect(holdsAdminGrant(scoped, { role: "admin", status: "active" }, null, "team-a")).toBe(false);
    // A namespace the token names at admin, with no grant row of the person's.
    expect(holdsAdminGrant(scoped, undefined, "admin", "team-a")).toBe(true);
  });
});

describe("holdsAdminGrant on a repository (its Access tab)", () => {
  it("counts no reach alone, which covers no repository above viewer", () => {
    // `authz._reach_covers`: an org admin's own reach covers no repository, and a platform
    // admin's claim reaches nothing.
    expect(holdsAdminGrant(orgAdmin, undefined, null, "code-app", "dev")).toBe(false);
    expect(holdsAdminGrant(platform, undefined, null, "code-app", "dev")).toBe(false);
    // An org admin administers a namespace that is no repository.
    expect(holdsAdminGrant(orgAdmin, undefined, null, "team-b")).toBe(true);
    expect(holdsAdminGrant(platform, undefined, null, "team-b")).toBe(false);
  });

  it("counts a claim that covers the repository, and the role its rows answer", () => {
    // A `*` admin claim covers it at the gate's claim step, and auth off checks nothing.
    expect(holdsAdminGrant(starAdmin, undefined, null, "code-app", "dev")).toBe(true);
    expect(holdsAdminGrant({ ...orgAdmin, namespaces: ["*"] }, undefined, null, "code-app", "dev")).toBe(true);
    expect(holdsAdminGrant(authOff, undefined, null, "code-app", "dev")).toBe(true);
    // A `*` claim covers its token's own org alone (`AuthorizationClaims.claims_org`).
    const star: WhoAmI = { ...orgAdmin, namespaces: ["*"] };
    expect(holdsAdminGrant(star, undefined, null, "code-app", "acme")).toBe(false);
    expect(holdsAdminGrant({ ...star, org: "*" }, undefined, null, "code-app", "acme")).toBe(false);
    // A maintainer grant of the caller's own in the repository's grant list.
    expect(holdsAdminGrant(orgAdmin, { role: "admin", status: "active" }, null, "code-app", "dev")).toBe(true);
    // A token that names it: the gate's answer on its list_mine row, capped at a grant held there.
    const named: WhoAmI = { ...orgAdmin, namespaces: ["code-app"] };
    expect(holdsAdminGrant(named, undefined, "admin", "code-app", "dev")).toBe(true);
    expect(holdsAdminGrant(named, { role: "viewer", status: "active" }, "viewer", "code-app", "dev")).toBe(false);
  });
});

describe("holdsOrgAdmin (an org admin's own token: the grant ops, the org admins, the owner address)", () => {
  it("is an org admin's own token of the org, as whoami's org_reach answers it", () => {
    expect(holdsOrgAdmin(orgAdmin, "dev")).toBe(true);
    expect(holdsOrgAdmin(orgAdmin, "acme")).toBe(false);
    // `authz.org_reach`: a platform admin's claim is no org_admin.
    expect(holdsOrgAdmin(platform, "dev")).toBe(false);
    expect(holdsOrgAdmin({ ...orgAdmin, roles: ["PLATFORM_ADMIN", "ORG_ADMIN"] }, "dev")).toBe(true);
    // An org admin's `*` claim in a third-party client's session reads the org (`reads_org`)
    // but holds no org admin's own reach.
    expect(holdsOrgAdmin({ ...orgAdmin, namespaces: ["*"], org_reach: false }, "dev")).toBe(false);
    expect(holdsOrgAdmin(adminJwt, "dev")).toBe(false);
    expect(holdsOrgAdmin(authOff, "dev")).toBe(false);
    expect(holdsOrgAdmin(null, "dev")).toBe(false);
  });
});

describe("administersOrgOf (an ORG_ADMIN op that names no namespace: authz.org_admin_of)", () => {
  // Fails when an org admin of another org, a platform admin in an org it opened included,
  // is offered the org's controls, or when an org admin's token without its own reach, which
  // keeps this authority, is refused them.
  it.each([
    ["an org admin's own token", orgAdmin, "dev", true],
    ["an org admin's token without its own reach", { ...orgAdmin, reads_org: false, org_reach: false }, "dev", true],
    ["an org admin of another org", orgAdmin, "acme", false],
    [
      "a platform admin in an org it opened",
      { ...orgAdmin, org: "ops", roles: ["PLATFORM_ADMIN", "ORG_ADMIN"] },
      "dev",
      false,
    ],
    ["an org admin's token of `*`", { ...orgAdmin, org: "*" }, "*", false],
    ["a namespace admin", adminJwt, "dev", false],
    ["a platform admin", platform, "dev", false],
  ])("answers as the server admits %s", (_, whoami: WhoAmI, org, admits) => {
    expect(administersOrgOf(whoami, org)).toBe(admits);
  });

  it("answers no before whoami is read", () => {
    expect(administersOrgOf(null, "dev")).toBe(false);
  });
});

describe("orgWideAdmin (the org-wide view of an org, with sign-in on or off)", () => {
  // Fails when a token the server refuses the org-wide view to is offered it:
  // `authz.org_reach` asks an org admin's own reach over the org (whoami's `org_reach`),
  // which no platform admin, third-party client's session or token of another org holds.
  // Sign-in off checks no caller.
  it.each([
    ["an org admin's own token", orgAdmin, "dev", true],
    ["a platform admin", platform, "dev", false],
    ["an org admin's third-party session", { ...orgAdmin, org_reach: false }, "dev", false],
    ["an org admin of another org", orgAdmin, "acme", false],
    ["a namespace admin", adminJwt, "dev", false],
    ["sign-in off", authOff, "dev", true],
  ])("answers as the server admits %s", (_, whoami: WhoAmI, org, shown) => {
    expect(orgWideAdmin(whoami, org)).toBe(shown);
  });

  it("answers no before whoami is read", () => {
    expect(orgWideAdmin(null, "dev")).toBe(false);
  });
});

describe("readsOrgWhole (an org-wide audit.list or cost.summary: context.reads_every_namespace)", () => {
  // Fails when a token the server narrows to its own namespaces is offered the org's read:
  // the server reads the org whole only for an org_admin claim on a token of the org that
  // it admits past its claim, an org admin's own reach or a flat `*` claim.
  it.each([
    ["an org admin's own token", orgAdmin, "dev", true],
    [
      "an org admin's `*` claim without its own reach",
      { ...orgAdmin, namespaces: ["*"], org_reach: false },
      "dev",
      true,
    ],
    [
      "an org admin's third-party, delegated or scoped token",
      { ...orgAdmin, reads_org: false, org_reach: false },
      "dev",
      false,
    ],
    ["an org admin of another org", orgAdmin, "acme", false],
    ["a platform admin in an org it opened", { ...orgAdmin, roles: ["PLATFORM_ADMIN", "ORG_ADMIN"] }, "acme", false],
    ["an admin `*` claim", starAdmin, "dev", false],
    ["a platform admin", platform, "dev", false],
    ["sign-in off", authOff, "dev", true],
  ])("answers as the server reads the org for %s", (_, whoami: WhoAmI, org, whole) => {
    expect(readsOrgWhole(whoami, org)).toBe(whole);
  });

  it("answers no before whoami is read", () => {
    expect(readsOrgWhole(null, "dev")).toBe(false);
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

describe("canUpdateNamespace on a repository (a row of kind code)", () => {
  const scope = { org: "dev", namespace: "code-app" };
  const repository = { classification: "standard" as const, kind: "code" as const };
  const grant = (role: MyNamespaceEntry["role"]) => listed([{ ...row("code-app", role), kind: "code" }], true);

  // `authz._reach_covers`: an org admin's own reach covers no repository, a platform admin's
  // claim reaches nothing, and namespace.register is no op that administers access.
  it("refuses an org admin's own token, or a platform admin's, that holds no maintainer grant there", () => {
    expect(canUpdateNamespace(orgAdmin, listed([], true), scope, repository)).toBe(false);
    expect(canUpdateNamespace(orgAdmin, grant("viewer"), scope, repository)).toBe(false);
    expect(canUpdateNamespace(platform, listed([], true), scope, repository)).toBe(false);
    // A grant list not read yet names no maintainer.
    expect(canUpdateNamespace(orgAdmin, null, scope, repository)).toBe(false);
    // The same token and rows on a namespace that is no repository: the reach administers it.
    expect(canUpdateNamespace(orgAdmin, grant("viewer"), scope, { ...repository, kind: "memory" })).toBe(true);
  });

  it("admits a maintainer by grant, a claim that covers the repository, and auth off", () => {
    expect(canUpdateNamespace(orgAdmin, grant("admin"), scope, repository)).toBe(true);
    expect(canUpdateNamespace(writerJwt, grant("admin"), scope, repository)).toBe(true);
    expect(canUpdateNamespace(starAdmin, listed([], true), scope, repository)).toBe(true);
    expect(canUpdateNamespace(authOff, null, scope, repository)).toBe(true);
  });

  it("admits the owner the server says completes the row", () => {
    expect(canUpdateNamespace(writerJwt, [], scope, { ...repository, completes_registration: true })).toBe(true);
  });

  it("keeps a restricted repository on the restricted gate", () => {
    const restricted = { ...repository, classification: "restricted" as const };
    const named: WhoAmI = { ...adminJwt, namespaces: ["code-app"] };
    expect(canUpdateNamespace(named, grant("admin"), scope, restricted)).toBe(true);
    expect(canUpdateNamespace(starAdmin, grant("admin"), scope, restricted)).toBe(false);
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
