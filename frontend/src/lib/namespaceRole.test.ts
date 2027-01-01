import { act, renderHook } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { type MyNamespaceEntry, type WhoAmI, getNamespace, storedToken } from "../api";
import { recoverMemberships } from "./recoverMemberships";
import { currentMine, membershipToken, sharedMine, storageBlocked } from "./sharedReads";
import { canWrite, needsRole, roleOnNamespace, resetNamespaceRoleCache, useNamespaceRoleRead } from "./namespaceRole";
import { useStore } from "./state";
import { useWriterReason } from "./callReason";
import { canEditGuide, roleOnRepository } from "./namespaceUpdate";

const LIMITS = "its own role, and any grant it acts within there, limit it.";

const listMine = vi.fn<(org: string) => Promise<MyNamespaceEntry[]>>();
vi.mock("../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api")>()),
  storedToken: vi.fn((): string | null => null),
  getNamespace: vi.fn(),
  listMine: (org: string) => listMine(org),
}));

// The role chip and the write-CTA gate share this one rule.

const row = (
  namespace: string,
  role: MyNamespaceEntry["role"],
  status: MyNamespaceEntry["status"] = "active",
): MyNamespaceEntry => ({
  namespace,
  role,
  status,
  visibility: "private",
  description: "",
  joined_at: null,
  is_new: false,
});

const user = (roles: string[]): WhoAmI => ({ authenticated: true, subject: "u@example.com", org: "dev", roles });
// list_mine's rows with what it says beside them: `true` when the gate answered the token's
// own role on each row it is asked on, `false` when it could not.
const listed = (rows: MyNamespaceEntry[], token_roles_read: boolean) => Object.assign(rows, { token_roles_read });

describe("roleOnNamespace", () => {
  it("is unknown without whoami or a namespace", () => {
    expect(roleOnNamespace(null, [], "team")).toBeNull();
    expect(roleOnNamespace(user(["WRITER"]), [], "")).toBeNull();
  });

  it("auth off: the operator is admin everywhere", () => {
    expect(roleOnNamespace({ authenticated: false }, null, "local")).toBe("admin");
  });

  it("an admin claim the server admits past its claim wins before list_mine is even read", () => {
    // The platform role is no namespace's: it waits for list_mine as any token does.
    expect(roleOnNamespace(user(["PLATFORM_ADMIN"]), null, "team")).toBeNull();
    expect(roleOnNamespace({ ...user(["org_admin"]), reads_org: true }, [row("team", "viewer")], "team")).toBe("admin");
    // A flat `*` admin claim, on a namespace with no row.
    expect(roleOnNamespace({ ...user(["ADMIN"]), namespaces: ["*"], reads_org: true }, [], "team")).toBe("admin");
  });

  it("reads a flat admin claim over named namespaces from the namespace's row", () => {
    const flat: WhoAmI = { ...user(["admin"]), namespaces: ["shared"], reads_org: false };
    const mine = [{ ...row("shared", "jwt"), token_role: "admin" as const }, row("team", "viewer")];
    // The token does not name team: the viewer grant held there decides, as at the gate.
    expect(roleOnNamespace(flat, mine, "team")).toBe("viewer");
    expect(roleOnNamespace(flat, mine, "shared")).toBe("admin");
    // No row is the server's to decide, as for a writer token.
    expect(roleOnNamespace(flat, mine, "elsewhere")).toBeNull();
    expect(roleOnNamespace(flat, null, "shared")).toBeNull();
    // A claim-only row without the gate's answer takes the flat claim, admin included.
    expect(roleOnNamespace(flat, [row("shared", "jwt")], "shared")).toBe("admin");
    expect(roleOnNamespace({ ...flat, roles: ["ORG_ADMIN"] }, [row("shared", "jwt")], "shared")).toBe("admin");
  });

  it("reads an org admin's role per row from an older replica's whoami, which has no reads_org", () => {
    const orgAdmin = user(["ORG_ADMIN"]);
    expect(roleOnNamespace(orgAdmin, [row("team", "writer")], "team")).toBe("writer");
    expect(roleOnNamespace(orgAdmin, [], "team")).toBeNull();
  });

  it("a platform_admin the token does not wield is its writer claim, as the server counts it", () => {
    const heldOnly: WhoAmI = { ...user(["PLATFORM_ADMIN"]), wielded_roles: ["WRITER"] };
    expect(roleOnNamespace(heldOnly, [row("team", "jwt")], "team")).toBe("writer");
    expect(roleOnNamespace(heldOnly, [row("team", "viewer")], "team")).toBe("viewer");
    expect(roleOnNamespace(heldOnly, [], "team")).toBeNull();
  });

  it("is unknown while list_mine is loading or failed", () => {
    expect(roleOnNamespace(user(["WRITER"]), null, "team")).toBeNull();
  });

  it("takes the grant row's role", () => {
    const mine = [row("team", "viewer"), row("mine", "admin")];
    expect(roleOnNamespace(user(["WRITER"]), mine, "team")).toBe("viewer");
    expect(roleOnNamespace(user(["WRITER"]), mine, "mine")).toBe("admin");
  });

  it("a claim-only namespace takes the token's flat role — the audit's viewer case", () => {
    const mine = [row("reporter-public", "jwt")];
    expect(roleOnNamespace(user(["VIEWER"]), mine, "reporter-public")).toBe("viewer");
    expect(roleOnNamespace(user(["WRITER"]), mine, "reporter-public")).toBe("writer");
    expect(roleOnNamespace(user([]), mine, "reporter-public")).toBeNull();
  });

  it("reads a claim-only row the gate answered with no role as none, below viewer", () => {
    // A restricted namespace the token names, with no direct grant of its subject: the gate
    // admits the token at no role there, and list_mine says it read the token's roles.
    const flat: WhoAmI = { ...user(["ADMIN"]), namespaces: ["sealed"], reads_org: false };
    const sealed = () => [{ ...row("sealed", "jwt"), token_role: null }];
    expect(roleOnNamespace(flat, listed(sealed(), true), "sealed")).toBe("none");
    expect(roleOnNamespace({ ...flat, roles: ["VIEWER"] }, listed(sealed(), true), "sealed")).toBe("none");
    // A list that could not read the roles, or an older replica's without the flag, did not
    // say: the flat claim stands, as the claim reaches the namespace.
    expect(roleOnNamespace(flat, listed(sealed(), false), "sealed")).toBe("admin");
    expect(roleOnNamespace(flat, sealed(), "sealed")).toBe("admin");
  });

  it("never reads none from a row the tab added, which list_mine did not answer", () => {
    // The tab adds a row for a namespace the server admits a `*` claim to past its grants
    // (`readsOrg`, `lib/ownReach.ts`): the gate was not asked about it and the claim covers it.
    const reached = listed([{ ...row("team-x", "jwt"), added: true as const }], true);
    const starWriter: WhoAmI = { ...user(["WRITER"]), namespaces: ["*"], reads_org: true };
    expect(roleOnNamespace(starWriter, reached, "team-x")).toBe("writer");
    expect(canWrite(roleOnNamespace(starWriter, reached, "team-x"))).toBe(true);
    // A token whose role is its own on each row has none the tab can read there: unknown.
    const scoped: WhoAmI = { ...user([]), ns_roles: { "team-x": "writer" } };
    expect(roleOnNamespace(scoped, reached, "team-x")).toBeNull();
    // Under an org admin's own reach the row says nothing: the reach is admin where it covers
    // the namespace, and it covers no repository (`authz._reach_covers`).
    const orgAdmin: WhoAmI = { ...user(["ORG_ADMIN"]), reads_org: true };
    expect(roleOnNamespace(orgAdmin, reached, "team-x")).toBe("admin");
    expect(roleOnRepository(orgAdmin, reached, "team-x", "dev")).toBeNull();
  });

  it("reads a `*` claim over a grant row as the higher of the two, as the gate admits either", () => {
    // `authz.claim_cap` caps only a namespace the token names: a `*` claim passes the gate's
    // claim step at its own role, and the grant step at the grant's.
    const star = (roles: string[], namespaces = ["*"]): WhoAmI => ({ ...user(roles), namespaces, reads_org: true });
    const mine = listed(
      [row("team", "viewer"), row("mine", "admin"), { ...row("lent", "viewer"), inherited: true }],
      true,
    );
    expect(roleOnNamespace(star(["WRITER"]), mine, "team")).toBe("writer");
    expect(roleOnNamespace(star(["WRITER"]), mine, "mine")).toBe("admin");
    expect(roleOnNamespace(star(["VIEWER"]), mine, "team")).toBe("viewer");
    expect(roleOnNamespace(star(["VIEWER"]), mine, "mine")).toBe("admin");
    // A grant read through a creator is a grant step too.
    expect(roleOnNamespace(star(["WRITER"]), mine, "lent")).toBe("writer");
    // A token that also names the namespace is capped at the grant held there.
    expect(roleOnNamespace(star(["WRITER"], ["*", "team"]), mine, "team")).toBe("viewer");
    // A claim over named namespaces that does not name it: the grant alone.
    expect(roleOnNamespace(star(["WRITER"], ["mine"]), mine, "team")).toBe("viewer");
    // A collection is reached only through a grant (`server/auth/sharing.py`): no claim adds to it.
    const shelf = listed([{ ...row("col-q3", "viewer"), kind: "collection" as const }], true);
    expect(roleOnNamespace(star(["WRITER"]), shelf, "col-q3")).toBe("viewer");
  });

  it("caps a `*` admin claim at the grant held on a namespace the token also names", () => {
    const starNamed: WhoAmI = { ...user(["ADMIN"]), namespaces: ["*", "team"], reads_org: true };
    const mine = listed([row("team", "viewer")], true);
    expect(roleOnNamespace(starNamed, mine, "team")).toBe("viewer");
    expect(roleOnNamespace(starNamed, mine, "elsewhere")).toBe("admin");
    // Its role there is the row's: unknown until list_mine is read.
    expect(roleOnNamespace(starNamed, null, "team")).toBeNull();
    expect(roleOnNamespace(starNamed, null, "elsewhere")).toBe("admin");
    // No grant row of its subject there: the gate's answer on the claim-only row.
    const claimOnly = listed([{ ...row("team", "jwt"), token_role: "admin" as const }], true);
    expect(roleOnNamespace(starNamed, claimOnly, "team")).toBe("admin");
    // An org admin's own reach is capped by no grant row.
    const orgAdmin: WhoAmI = { ...user(["ORG_ADMIN"]), namespaces: ["team"], reads_org: true };
    expect(roleOnNamespace(orgAdmin, mine, "team")).toBe("admin");
  });

  it("reads a repository's role from its rows for a caller whose own reach alone names it", () => {
    // `authz._reach_covers`: an org admin's own reach covers no repository.
    const orgAdmin: WhoAmI = { ...user(["ORG_ADMIN"]), reads_org: true };
    const none = listed([], true);
    expect(roleOnRepository(orgAdmin, none, "code-app", "dev")).toBeNull();
    expect(roleOnRepository(orgAdmin, null, "code-app", "dev")).toBeNull();
    // The gate's answer to that read on a row wins.
    const refused = listed([{ ...row("code-app", "jwt"), token_role: null }], true);
    expect(roleOnRepository(orgAdmin, refused, "code-app", "dev")).toBe("none");
    expect(roleOnRepository(orgAdmin, listed([row("code-app", "viewer")], true), "code-app", "dev")).toBe("viewer");
    expect(roleOnRepository(orgAdmin, listed([row("code-app", "admin")], true), "code-app", "dev")).toBe("admin");
    // A row the tab added for a link the reach opened says nothing of a role there.
    const reached = listed([{ ...row("code-app", "jwt"), added: true as const }], true);
    expect(roleOnRepository(orgAdmin, reached, "code-app", "dev")).toBeNull();
    // A token that names the repository: the gate's answer on its claim-only row.
    const named: WhoAmI = { ...orgAdmin, namespaces: ["code-app"] };
    const claimOnly = listed([{ ...row("code-app", "jwt"), token_role: "admin" as const }], true);
    expect(roleOnRepository(named, claimOnly, "code-app", "dev")).toBe("admin");
    // A `*` admin claim covers the repository at the gate's claim step, and auth off checks nothing.
    expect(roleOnRepository({ ...orgAdmin, namespaces: ["*"] }, none, "code-app", "dev")).toBe("admin");
    expect(roleOnRepository({ authenticated: false }, null, "code-app", "dev")).toBe("admin");
    // A `*` claim covers the namespaces of its token's own org alone
    // (`AuthorizationClaims.claims_org`): in another org the rows decide.
    const star: WhoAmI = { ...orgAdmin, namespaces: ["*"] };
    expect(roleOnRepository(star, none, "code-app", "acme")).toBeNull();
    expect(roleOnRepository(star, listed([row("code-app", "viewer")], true), "code-app", "acme")).toBe("viewer");
    expect(roleOnRepository({ ...star, org: "*" }, none, "code-app", "acme")).toBeNull();
    // A platform admin's claim reaches no repository, and nor does any other caller's.
    const platform = user(["PLATFORM_ADMIN"]);
    expect(roleOnRepository(platform, none, "code-app", "dev")).toBeNull();
    expect(roleOnRepository(platform, listed([row("code-app", "viewer")], true), "code-app", "dev")).toBe("viewer");
    const writer = user(["WRITER"]);
    expect(roleOnRepository(writer, listed([row("code-app", "viewer")], true), "code-app", "dev")).toBe("viewer");
    expect(roleOnRepository(null, none, "code-app", "dev")).toBeNull();
    // Elsewhere the same reach is admin with no row.
    expect(roleOnNamespace(orgAdmin, none, "team")).toBe("admin");
  });

  it("takes the role the server's gate gives the token there (token_role) over the claim and the grant", () => {
    // A token scoped per namespace (`ns_roles`) carries no flat role.
    const scoped: WhoAmI = { ...user([]), ns_roles: { gated: "admin", team: "viewer" } };
    const mine = [
      { ...row("gated", "jwt"), token_role: "admin" as const },
      { ...row("team", "admin"), token_role: "viewer" as const },
      row("notes", "writer"),
    ];
    expect(roleOnNamespace(scoped, mine, "gated")).toBe("admin");
    // The person admins team; this token holds viewer there.
    expect(roleOnNamespace(scoped, mine, "team")).toBe("viewer");
    // A grant row without one (from a replica that does not answer it) is the server's to
    // decide: the person's writer grant is the most this token holds there, not what it holds.
    expect(roleOnNamespace(scoped, mine, "notes")).toBeNull();
    expect(roleOnNamespace(scoped, listed([row("notes", "writer")], false), "notes")).toBeNull();
    // In a list that read the token's roles, the gate answered: the token holds none there.
    expect(roleOnNamespace(scoped, listed([row("notes", "writer")], true), "notes")).toBe("none");
    expect(roleOnNamespace(scoped, listed([{ ...row("lent", "writer"), inherited: true }], true), "lent")).toBe("none");
    // A pending row is not asked about: unknown either way.
    expect(roleOnNamespace(scoped, listed([row("notes", "writer", "pending")], true), "notes")).toBeNull();
    // A flat token's claim-only row the gate could not read takes the flat claim.
    expect(roleOnNamespace(user(["WRITER"]), [{ ...row("x", "jwt"), token_role: null }], "x")).toBe("writer");
  });

  it("reads a delegated token's admin claim per namespace, as its creator's grants cap it", () => {
    const delegated: WhoAmI = { ...user(["ADMIN"]), delegated: true };
    const mine = [{ ...row("team", "admin"), token_role: "viewer" as const }, row("ops", "admin")];
    expect(roleOnNamespace(delegated, mine, "team")).toBe("viewer");
    expect(roleOnNamespace(delegated, mine, "ops")).toBeNull();
    expect(roleOnNamespace(delegated, mine, "elsewhere")).toBeNull();
  });

  it("a pending join or a namespace not in the list is unknown, not viewer", () => {
    expect(roleOnNamespace(user(["WRITER"]), [row("team", "writer", "pending")], "team")).toBeNull();
    expect(roleOnNamespace(user(["WRITER"]), [row("other", "writer")], "team")).toBeNull();
  });

  it("no row is unknown, under a `*` claim or a named one, and so is a pending row", () => {
    const named = (roles: string[], namespaces: string[]) => ({ ...user(roles), namespaces });
    expect(roleOnNamespace(named(["WRITER"], ["*"]), [], "team")).toBeNull();
    expect(roleOnNamespace(named(["VIEWER"], ["team"]), [], "team")).toBeNull();
    // A pending row is unknown on purpose, whatever the token claims.
    expect(roleOnNamespace(named(["WRITER"], ["*"]), [row("team", "writer", "pending")], "team")).toBeNull();
  });
});

describe("needsRole", () => {
  it("names the role, the namespace and who grants it", () => {
    expect(needsRole("writer", "team", null)).toBe("Needs writer on team. An admin of it can grant that.");
    expect(needsRole("admin", "team", null)).toBe("Needs admin on team. An admin of it can grant that.");
  });

  it("tells a token whose role is its own that it holds none there, where the server said so", () => {
    const scoped: WhoAmI = { ...user([]), ns_roles: { team: "viewer" } };
    expect(needsRole("writer", "team", scoped, "none")).toBe(
      `Needs writer on team. This token holds no role there: ${LIMITS}`,
    );
    expect(needsRole("admin", "acme/app @ main", scoped, "none", true)).toBe(
      `Needs maintainer on acme/app @ main. This token holds no role there: ${LIMITS}`,
    );
    // Unknown stays the server's to decide, and a flat token is told who grants the role.
    expect(needsRole("writer", "team", scoped, null)).toBe(
      "The server decides this token's access to team; it does not show here.",
    );
    expect(needsRole("writer", "team", user(["ADMIN"]), "none")).toBe(
      "Needs writer on team. An admin of it can grant that.",
    );
  });
});

describe("canWrite", () => {
  it("locks a known viewer and a token the server said holds no role, never an unknown role", () => {
    expect(canWrite("viewer")).toBe(false);
    expect(canWrite("none")).toBe(false);
    expect(canWrite("writer")).toBe(true);
    expect(canWrite("admin")).toBe(true);
    expect(canWrite(null)).toBe(true);
  });
});

describe("canEditGuide", () => {
  it("lets a known writer or admin write a namespace's guide", () => {
    expect(canEditGuide("writer", "team")).toBe(true);
    expect(canEditGuide("admin", "personal-alice")).toBe(true);
  });

  it("keeps a viewer, no role, an unknown role and a personal collection reading", () => {
    expect(canEditGuide("viewer", "team")).toBe(false);
    expect(canEditGuide("none", "team")).toBe(false);
    expect(canEditGuide(null, "team")).toBe(false);
    expect(canEditGuide("admin", "col-me-alice")).toBe(false);
  });
});

describe("useNamespaceRoleRead", () => {
  afterEach(() => {
    resetNamespaceRoleCache();
    listMine.mockReset();
    vi.mocked(storedToken).mockReturnValue(null);
    useStore.setState({ whoami: null, identity: null, myNamespaces: null });
  });

  const signIn = () =>
    useStore.setState({
      whoami: user(["USER"]),
      identity: { org: "dev", namespace: "team", agent: "loom-ui" },
      myNamespaces: null,
    });

  it.each(["unavailable", "absent", "missing row", "omitted"])(
    "keeps a verified denial when the next gate answer is %s",
    async (reason) => {
      signIn();
      const admin = { ...user(["ORG_ADMIN"]), namespaces: ["sealed"], reads_org: true };
      const sealed = { ...row("sealed", "jwt"), token_role: null };
      useStore.setState({ whoami: admin, myNamespaces: listed([sealed, row("team", "admin")], true) });
      const held = (name: string) => roleOnNamespace(admin, useStore.getState().myNamespaces, name);
      expect(held("sealed")).toBe("none");
      for (let i = 0; i < 2; i++) {
        resetNamespaceRoleCache();
        const rows = reason === "missing row" || reason === "omitted" ? [] : [sealed];
        listMine.mockResolvedValueOnce(reason === "absent" ? rows : listed(rows, reason === "omitted"));
        const refreshed = await recoverMemberships("dev");
        expect(held("sealed")).toBe("none");
        expect(roleOnNamespace(admin, refreshed, "sealed")).toBe("none");
        expect(refreshed.some((r) => r.namespace === "team")).toBe(false);
      }
      resetNamespaceRoleCache();
      listMine.mockResolvedValueOnce(listed([{ ...sealed, token_role: "viewer" as const }], true));
      await recoverMemberships("dev");
      expect(held("sealed")).toBe("viewer");
    },
  );

  it.each(["viewer", "writer"] as const)(
    "limits a new grant to %s after the server refused a named namespace",
    async (role) => {
      signIn();
      const admin = { ...user(["ORG_ADMIN"]), namespaces: ["sealed"], reads_org: true };
      const sealed = { ...row("sealed", "jwt"), token_role: null };
      useStore.setState({ whoami: admin, myNamespaces: listed([sealed], true) });
      for (const grant of [role, role, "viewer"] as const) {
        resetNamespaceRoleCache();
        listMine.mockResolvedValueOnce(listed([row("sealed", grant)], true));
        const answer = await recoverMemberships("dev");
        expect(roleOnNamespace(admin, answer, "sealed")).toBe(grant);
        expect(roleOnNamespace(admin, useStore.getState().myNamespaces, "sealed")).toBe(grant);
      }
      resetNamespaceRoleCache();
      listMine.mockResolvedValueOnce(listed([], true));
      expect(roleOnNamespace(admin, await recoverMemberships("dev"), "sealed")).toBe("none");
      resetNamespaceRoleCache();
      listMine.mockResolvedValueOnce(listed([{ ...sealed, token_role: "admin" as const }], true));
      expect(roleOnNamespace(admin, await recoverMemberships("dev"), "sealed")).toBe("admin");
    },
  );

  it("checks again under a narrower token even before the same person's identity check answers", async () => {
    signIn();
    vi.mocked(storedToken).mockReturnValue("first");
    let answer!: (rows: MyNamespaceEntry[]) => void;
    listMine.mockImplementationOnce(() => new Promise((r) => (answer = r)));
    const old = recoverMemberships("dev");
    vi.mocked(storedToken).mockReturnValue("second");
    answer([row("team", "admin")]);
    await expect(old).rejects.toThrow();
    listMine.mockResolvedValueOnce([row("team", "viewer")]);
    expect(await recoverMemberships("dev")).toEqual([row("team", "viewer")]);
    expect(listMine).toHaveBeenCalledTimes(2);
  });

  it("forgets even a completed membership read when the token changes", async () => {
    signIn();
    vi.mocked(storedToken).mockReturnValue("first");
    listMine.mockResolvedValueOnce([row("team", "admin")]);
    await sharedMine("dev");
    vi.mocked(storedToken).mockReturnValue("second");
    listMine.mockResolvedValueOnce([row("team", "viewer")]);
    expect(await recoverMemberships("dev")).toEqual([row("team", "viewer")]);
  });

  it("rejects a membership read when session storage is blocked and forgets the previous answer", async () => {
    signIn();
    listMine.mockResolvedValueOnce([row("team", "admin")]);
    const previous = sharedMine("dev");
    await previous;
    vi.mocked(storedToken).mockImplementationOnce(() => {
      throw new DOMException("blocked", "SecurityError");
    });
    await expect(sharedMine("dev")).rejects.toThrow();
    expect(currentMine("dev", previous)).toBe(false);
    expect(listMine).toHaveBeenCalledTimes(1);
    listMine.mockResolvedValueOnce([row("team", "viewer")]);
    expect(await sharedMine("dev")).toEqual([row("team", "viewer")]);
  });

  it("preserves a newer list when an older access check loses storage", async () => {
    signIn();
    useStore.setState({ reachRefused: "team" });
    listMine.mockResolvedValueOnce([row("team", "admin")]);
    let latest!: Promise<MyNamespaceEntry[]>;
    vi.mocked(getNamespace).mockImplementationOnce(async () => {
      resetNamespaceRoleCache();
      listMine.mockResolvedValueOnce([row("team", "viewer")]);
      latest = sharedMine("dev");
      await latest;
      throw new DOMException("blocked", "SecurityError");
    });
    try {
      await expect(recoverMemberships("dev")).rejects.toBe(storageBlocked);
      expect(useStore.getState().myNamespaces).toBeNull();
      expect(sharedMine("dev")).toBe(latest);
      expect(await latest).toEqual([row("team", "viewer")]);
      expect(listMine).toHaveBeenCalledTimes(2);
    } finally {
      useStore.setState({ reachRefused: null });
      vi.mocked(getNamespace).mockReset();
    }
  });

  it.each(["during", "inside the request for", "after"])(
    "explains blocked storage %s a second check of a refused namespace",
    async (when) => {
      signIn();
      useStore.setState({ reachRefused: "team" });
      listMine.mockResolvedValueOnce([row("team", "admin")]);
      vi.mocked(getNamespace).mockImplementationOnce(async () => {
        if (when === "inside the request for") throw new DOMException("blocked", "SecurityError");
        vi.mocked(storedToken).mockImplementationOnce(() => {
          throw new DOMException("blocked", "SecurityError");
        });
        if (when === "during") membershipToken();
        return null;
      });
      try {
        await expect(recoverMemberships("dev")).rejects.toBe(storageBlocked);
        expect(getNamespace).toHaveBeenCalledWith({ org: "dev", namespace: "team" });
        expect(useStore.getState().myNamespaces).toBeNull();
        listMine.mockResolvedValueOnce([row("team", "viewer")]);
        expect(await sharedMine("dev")).toEqual([row("team", "viewer")]);
        expect(listMine).toHaveBeenCalledTimes(2);
      } finally {
        useStore.setState({ reachRefused: null });
        vi.mocked(getNamespace).mockReset();
      }
    },
  );

  it("reports a blocked session check when a membership answer arrives", async () => {
    signIn();
    let answer!: (rows: MyNamespaceEntry[]) => void;
    listMine.mockImplementationOnce(() => new Promise((r) => (answer = r)));
    const pending = sharedMine("dev");
    vi.mocked(storedToken).mockImplementationOnce(() => {
      throw new DOMException("blocked", "SecurityError");
    });
    answer([row("team", "admin")]);
    await expect(pending).rejects.toBe(storageBlocked);
    expect(currentMine("dev", pending)).toBe(false);
  });

  it.each(["sidebar", "second panel"])(
    "reports blocked storage after the %s clears a pending answer",
    async (reader) => {
      signIn();
      let answer!: (rows: MyNamespaceEntry[]) => void;
      listMine.mockImplementationOnce(() => new Promise((r) => (answer = r)));
      const pending = sharedMine("dev");
      vi.mocked(storedToken).mockImplementationOnce(() => {
        throw new DOMException("blocked", "SecurityError");
      });
      if (reader === "sidebar") expect(membershipToken()).toBeUndefined();
      else await expect(sharedMine("dev")).rejects.toBe(storageBlocked);
      answer([row("team", "admin")]);
      await expect(pending).rejects.toBe(storageBlocked);
      expect(currentMine("dev", pending)).toBe(false);
      listMine.mockResolvedValueOnce([row("team", "viewer")]);
      expect(await sharedMine("dev")).toEqual([row("team", "viewer")]);
    },
  );

  it.each(["sidebar", "second panel"])(
    "reports blocked storage when a request fails after the %s lost access",
    async (reader) => {
      signIn();
      let reject!: (error: Error) => void;
      listMine.mockImplementationOnce(() => new Promise((_, fail) => (reject = fail)));
      const pending = sharedMine("dev");
      vi.mocked(storedToken).mockImplementationOnce(() => {
        throw new DOMException("blocked", "SecurityError");
      });
      if (reader === "sidebar") expect(membershipToken()).toBeUndefined();
      else await expect(sharedMine("dev")).rejects.toBe(storageBlocked);
      reject(new Error("timeout"));
      await expect(pending).rejects.toBe(storageBlocked);
      expect(currentMine("dev", pending)).toBe(false);
    },
  );

  it("drops a pending answer if the session becomes unreadable, even when storage recovers", async () => {
    signIn();
    let answer!: (rows: MyNamespaceEntry[]) => void;
    listMine.mockImplementationOnce(() => new Promise((r) => (answer = r)));
    const pending = sharedMine("dev");
    vi.mocked(storedToken).mockImplementationOnce(() => {
      throw new DOMException("blocked", "SecurityError");
    });
    expect(currentMine("dev", pending)).toBe(false);
    answer([row("team", "admin")]);
    await expect(pending).rejects.toThrow();
    listMine.mockResolvedValueOnce([row("team", "viewer")]);
    expect(await sharedMine("dev")).toEqual([row("team", "viewer")]);
  });

  it("does not restore a stale role when a separate answer fills the empty store first", async () => {
    signIn();
    listMine.mockResolvedValueOnce([row("team", "admin")]);
    await sharedMine("dev");
    expect(useStore.getState().myNamespaces).toBeNull();
    useStore.getState().setMyNamespaces([row("team", "viewer")]);
    listMine.mockResolvedValueOnce([row("team", "viewer")]);
    expect(await recoverMemberships("dev")).toEqual([row("team", "viewer")]);
    expect(useStore.getState().myNamespaces).toEqual([row("team", "viewer")]);
    expect(listMine).toHaveBeenCalledTimes(2);
  });

  it("rejects a pending stale role when another request fills the empty store", async () => {
    signIn();
    let answer!: (rows: MyNamespaceEntry[]) => void;
    listMine.mockImplementationOnce(() => new Promise((r) => (answer = r)));
    const old = sharedMine("dev");
    useStore.getState().setMyNamespaces([row("team", "viewer")]);
    answer([row("team", "admin")]);
    await expect(old).rejects.toThrow();
    expect(useStore.getState().myNamespaces).toEqual([row("team", "viewer")]);
  });

  it("keeps a shared answer when the store merges in a reached namespace", async () => {
    signIn();
    const reached = { ...row("ops", "viewer"), added: true as const };
    useStore.setState({ reachedNamespaces: [reached] });
    try {
      const rows = [row("team", "viewer")];
      listMine.mockResolvedValueOnce(rows);
      const both = await Promise.all([recoverMemberships("dev"), recoverMemberships("dev")]);
      expect(both).toEqual([rows, rows]);
      expect(await sharedMine("dev")).toBe(rows);
      expect(useStore.getState().myNamespaces?.map((r) => r.namespace)).toEqual(["team", "ops"]);
      expect(listMine).toHaveBeenCalledTimes(1);
    } finally {
      useStore.setState({ reachedNamespaces: [] });
    }
  });

  it("keeps a shared answer current for both retries that fill the empty store", async () => {
    signIn();
    const rows = [row("team", "writer")];
    listMine.mockResolvedValueOnce(rows);
    const both = await Promise.all([recoverMemberships("dev"), recoverMemberships("dev")]);
    expect(both).toEqual([rows, rows]);
    expect(await sharedMine("dev")).toBe(rows);
    expect(useStore.getState().myNamespaces).toEqual(rows);
    expect(listMine).toHaveBeenCalledTimes(1);
  });

  it("does not restore a stale role from a completed read after the store gets a newer list", async () => {
    signIn();
    listMine.mockResolvedValueOnce([row("team", "admin")]);
    await recoverMemberships("dev");
    useStore.getState().setMyNamespaces([row("team", "viewer")]);
    listMine.mockResolvedValueOnce([row("team", "viewer")]);
    expect(await recoverMemberships("dev")).toEqual([row("team", "viewer")]);
    expect(useStore.getState().myNamespaces).toEqual([row("team", "viewer")]);
  });

  it("replaces a recovered grant after a later successful picker read", async () => {
    signIn();
    listMine.mockResolvedValueOnce([row("team", "admin")]);
    await recoverMemberships("dev");
    const { result } = renderHook(() => useNamespaceRoleRead("team"));
    expect(result.current.role).toBe("admin");
    resetNamespaceRoleCache();
    listMine.mockResolvedValueOnce([]);
    await act(async () => {
      await recoverMemberships("dev");
    });
    expect(result.current.rows).toEqual([]);
    expect(result.current.role).not.toBe("admin");
  });

  it.each(["fallback", "store"])("preserves a tighter role from the %s on a partial retry", async (source) => {
    signIn();
    const admin = { ...user(["ADMIN"]), namespaces: ["sealed"], reads_org: false };
    const sealed = row("sealed", "jwt");
    const capped = listed([{ ...sealed, token_role: "viewer" as const }], true);
    useStore.setState({ whoami: admin, myNamespaces: source === "store" ? capped : null });
    if (source === "fallback") listMine.mockResolvedValueOnce(capped);
    const { result } = renderHook(() => useNamespaceRoleRead("sealed"));
    await act(async () => {});
    expect(result.current.role).toBe("viewer");
    for (const rows of [[sealed], [row("sealed", "admin")]]) {
      resetNamespaceRoleCache();
      listMine.mockResolvedValueOnce(listed(rows, false));
      await act(async () => {
        await recoverMemberships("dev");
      });
      expect(["writer", "admin"]).not.toContain(result.current.role);
    }
    resetNamespaceRoleCache();
    listMine.mockResolvedValueOnce(listed([{ ...sealed, token_role: "admin" as const }], true));
    await act(async () => {
      await recoverMemberships("dev");
    });
    expect(result.current.role).toBe("admin");
  });

  it.each([null, "viewer", "writer"] as const)("respects a %s limit with a missing replacement", async (token_role) => {
    signIn();
    const admin = { ...user(["ORG_ADMIN"]), namespaces: ["sealed"], reads_org: true };
    const sealed = row("sealed", "jwt");
    useStore.setState({ whoami: admin });
    listMine.mockResolvedValueOnce(listed([{ ...sealed, token_role }], true));
    const { result, rerender } = renderHook(() => useNamespaceRoleRead("sealed"));
    await act(async () => {});
    expect(result.current.role).toBe(token_role ?? "none");
    resetNamespaceRoleCache();
    let fail!: (reason: Error) => void;
    listMine.mockImplementationOnce(() => new Promise((_, reject) => (fail = reject)));
    const refresh = recoverMemberships("dev");
    rerender();
    const pending = result.current;
    fail(new Error("offline"));
    await expect(refresh).rejects.toThrow("offline");
    rerender();
    expect(pending.rows).toBeNull();
    expect(pending.role).toBe("none");
    expect(result.current.rows).toBeNull();
    expect(result.current.role).toBe("none");

    listMine.mockResolvedValueOnce(listed([{ ...sealed, token_role: "admin" as const }], true));
    await act(async () => {
      await recoverMemberships("dev");
    });
    expect(result.current.role).toBe("admin");
  });

  it("keeps a verified denial from the fallback after the cache expires", async () => {
    signIn();
    const admin = { ...user(["ORG_ADMIN"]), namespaces: ["sealed"], reads_org: true };
    const sealed = { ...row("sealed", "jwt"), token_role: null };
    useStore.setState({ whoami: admin });
    listMine.mockResolvedValueOnce(listed([sealed], true));
    const { result } = renderHook(() => useNamespaceRoleRead("sealed"));
    await act(async () => {});
    expect(result.current.role).toBe("none");
    resetNamespaceRoleCache();
    listMine.mockResolvedValueOnce(listed([sealed], false));
    await act(async () => {
      await recoverMemberships("dev");
    });
    expect(result.current.role).toBe("none");
    resetNamespaceRoleCache();
    listMine.mockResolvedValueOnce(listed([{ ...sealed, token_role: "viewer" as const }], true));
    await act(async () => {
      await recoverMemberships("dev");
    });
    expect(result.current.role).toBe("viewer");
  });

  it("drops a local fallback when the token is replaced for the same person", async () => {
    signIn();
    vi.mocked(storedToken).mockReturnValue("wide");
    listMine.mockResolvedValueOnce([row("team", "admin")]);
    const { result } = renderHook(() => useNamespaceRoleRead("team"));
    await act(async () => {});
    expect(result.current.role).toBe("admin");
    listMine.mockRejectedValueOnce(new Error("offline"));
    vi.mocked(storedToken).mockReturnValue("narrow");
    await act(async () => {
      useStore.getState().setWhoami(user(["USER"]));
    });
    expect(result.current).toEqual({ role: null, rows: null, loading: false });
    expect(listMine).toHaveBeenCalledTimes(2);
  });

  it("drops a stale role for the next panel after leaving the namespace", async () => {
    signIn();
    let answer!: (rows: MyNamespaceEntry[]) => void;
    listMine.mockImplementationOnce(() => new Promise((r) => (answer = r)));
    const old = recoverMemberships("dev");
    useStore.setState({ identity: { org: "dev", namespace: "second", agent: "loom-ui" } });
    const { result } = renderHook(() => useNamespaceRoleRead("second"));
    expect(listMine).toHaveBeenCalledTimes(1);
    await act(async () => {
      answer([row("second", "admin")]);
      await expect(old).rejects.toThrow();
    });
    expect(result.current).toEqual({ role: null, rows: null, loading: false });
  });

  it("does not show a superseded retry in a panel that joined the read", async () => {
    signIn();
    let answer!: (rows: MyNamespaceEntry[]) => void;
    listMine.mockImplementationOnce(() => new Promise((r) => (answer = r)));
    const old = recoverMemberships("dev");
    const { result } = renderHook(() => useNamespaceRoleRead("team"));
    expect(listMine).toHaveBeenCalledTimes(1);
    resetNamespaceRoleCache();
    listMine.mockRejectedValueOnce(new Error("offline"));
    await expect(sharedMine("dev")).rejects.toThrow("offline");
    await act(async () => {
      answer([row("team", "admin")]);
      await expect(old).rejects.toThrow();
    });
    expect(useStore.getState().myNamespaces).toBeNull();
    expect(result.current).toEqual({ role: null, rows: null, loading: false });
  });

  it("is loading until list_mine answers, then holds the role", async () => {
    let answer: (rows: MyNamespaceEntry[]) => void = () => {};
    listMine.mockImplementationOnce(() => new Promise((r) => (answer = r)));
    signIn();
    const { result } = renderHook(() => useNamespaceRoleRead("team"));
    expect(result.current).toMatchObject({ role: null, loading: true });
    await act(async () => answer([row("team", "viewer")]));
    expect(result.current).toMatchObject({ role: "viewer", loading: false });
  });

  it("reads list_mine for a flat admin claim over named namespaces, and not for a `*` admin claim", async () => {
    let answer: (rows: MyNamespaceEntry[]) => void = () => {};
    listMine.mockImplementationOnce(() => new Promise((r) => (answer = r)));
    signIn();
    useStore.setState({ whoami: { ...user(["ADMIN"]), namespaces: ["shared"], reads_org: false } });
    const { result } = renderHook(() => useNamespaceRoleRead("team"));
    expect(result.current).toMatchObject({ role: null, loading: true });
    await act(async () => answer([{ ...row("shared", "jwt"), token_role: "admin" }, row("team", "viewer")]));
    expect(result.current).toMatchObject({ role: "viewer", loading: false });
    expect(listMine).toHaveBeenCalledTimes(1);
    // The server admits a `*` admin claim past what it names: the claim settles the role.
    resetNamespaceRoleCache();
    act(() => useStore.setState({ whoami: { ...user(["ADMIN"]), namespaces: ["*"], reads_org: true } }));
    expect(renderHook(() => useNamespaceRoleRead("team")).result.current).toEqual({
      role: "admin",
      loading: false,
      rows: null,
    });
    expect(listMine).toHaveBeenCalledTimes(1);
  });

  it("reads list_mine for a `*` admin claim on a namespace its token also names", async () => {
    // The gate caps the claim there at a grant its subject holds (`authz.claim_cap`).
    listMine.mockResolvedValue(listed([row("team", "viewer")], true));
    signIn();
    useStore.setState({ whoami: { ...user(["ADMIN"]), namespaces: ["*", "team"], reads_org: true } });
    const { result } = renderHook(() => useNamespaceRoleRead("team"));
    await act(async () => {});
    expect(result.current).toMatchObject({ role: "viewer", loading: false });
    expect(listMine).toHaveBeenCalledTimes(1);
    // On a namespace it does not name the claim is admin with no row.
    expect(roleOnNamespace(useStore.getState().whoami, null, "elsewhere")).toBe("admin");
    // With the rows in the store, a write on the named namespace needs writer.
    useStore.setState({ myNamespaces: listed([row("team", "viewer")], true) });
    const reason = renderHook(() => useWriterReason()).result.current;
    expect(reason("team")).toBe("Needs writer on team. An admin of it can grant that.");
    expect(reason("elsewhere")).toBeNull();
  });

  // Fails if the skip goes by the hook's own namespace: after a boot read that failed, a
  // `*` admin token that also names a namespace would never read its rows from a page on
  // another namespace, and its capped role on the named one would stay unread.
  it("reads list_mine for a `*` admin claim that names a namespace, from a page on any other", async () => {
    const rows = listed([row("team", "viewer")], true);
    listMine.mockResolvedValue(rows);
    signIn();
    useStore.setState({ whoami: { ...user(["ADMIN"]), namespaces: ["*", "team"], reads_org: true } });
    const { result } = renderHook(() => useNamespaceRoleRead("elsewhere"));
    // The claim is admin there at once; the rows are still read.
    expect(result.current).toMatchObject({ role: "admin", rows: null });
    await act(async () => {});
    expect(listMine).toHaveBeenCalledTimes(1);
    expect(result.current).toEqual({ role: "admin", loading: false, rows });
  });

  // Fails if a `*` admin claim settles the role on a collection, which only a grant
  // reaches: its row there would never be read while the store holds none.
  it("reads list_mine for a `*` admin claim on a collection, and takes the row's role", async () => {
    listMine.mockResolvedValue(listed([row("col-q3", "viewer")], true));
    signIn();
    useStore.setState({ whoami: { ...user(["ADMIN"]), namespaces: ["*"], reads_org: true } });
    const { result } = renderHook(() => useNamespaceRoleRead("col-q3"));
    expect(result.current).toMatchObject({ role: null, loading: true });
    await act(async () => {});
    expect(listMine).toHaveBeenCalledTimes(1);
    expect(result.current).toMatchObject({ role: "viewer", loading: false });
  });

  // Fails if an org admin's own reach settles the role on a token that names a namespace:
  // the row of a restricted one it names can answer no role, and would never be read.
  it("reads list_mine for an org admin's token that names a namespace", async () => {
    listMine.mockResolvedValue(listed([{ ...row("sealed", "jwt"), token_role: null }], true));
    signIn();
    useStore.setState({ whoami: { ...user(["ORG_ADMIN"]), namespaces: ["sealed"], reads_org: true } });
    const { result } = renderHook(() => useNamespaceRoleRead("sealed"));
    // Until the row answers, the reach reads as admin: the role is not held back.
    expect(result.current).toMatchObject({ role: "admin", loading: true });
    await act(async () => {});
    expect(listMine).toHaveBeenCalledTimes(1);
    expect(result.current).toMatchObject({ role: "none", loading: false });
  });

  // Pins the skip that stays: a claim that reads the same on every namespace needs no row.
  it("reads no list_mine for an admin claim with auth off or on a token that names no namespace", async () => {
    signIn();
    const settled: WhoAmI[] = [
      { ...user(["ADMIN"]), namespaces: ["*"], reads_org: true },
      { ...user(["ORG_ADMIN"]), reads_org: true },
      // Auth off names its default namespace (`authOffWhoami`) and checks nothing.
      { authenticated: false, namespaces: ["default"], roles: ["PLATFORM_ADMIN"] },
    ];
    for (const whoami of settled) {
      act(() => useStore.setState({ whoami }));
      const { result } = renderHook(() => useNamespaceRoleRead("elsewhere"));
      await act(async () => {});
      expect(result.current).toEqual({ role: "admin", loading: false, rows: null });
    }
    expect(listMine).not.toHaveBeenCalled();
  });

  it("tells a token the server said holds no role on a namespace that a write there needs writer", () => {
    signIn();
    useStore.setState({
      whoami: { ...user(["WRITER"]), namespaces: ["sealed"], reads_org: false },
      myNamespaces: listed([{ ...row("sealed", "jwt"), token_role: null }], true),
    });
    expect(renderHook(() => useWriterReason()).result.current("sealed")).toBe(
      "Needs writer on sealed. An admin of it can grant that.",
    );
  });

  it("tells a flat admin claim under a viewer grant that a write there needs writer", () => {
    signIn();
    useStore.setState({
      whoami: { ...user(["ADMIN"]), namespaces: ["shared"], reads_org: false },
      myNamespaces: [{ ...row("shared", "jwt"), token_role: "admin" }, row("team", "viewer")],
    });
    const reason = renderHook(() => useWriterReason()).result.current;
    expect(reason("team")).toBe("Needs writer on team. An admin of it can grant that.");
    expect(reason("shared")).toBeNull();
  });

  it("stops loading when list_mine fails, with the role unknown and the read failed", async () => {
    listMine.mockRejectedValueOnce(new Error("down"));
    signIn();
    const { result } = renderHook(() => useNamespaceRoleRead("team"));
    await act(async () => {});
    expect(result.current).toEqual({ role: null, loading: false, rows: null });
  });

  it("drops the rows of the org it left, and loads again for the new one", async () => {
    listMine.mockResolvedValueOnce([row("team", "writer")]);
    signIn();
    const { result } = renderHook(() => useNamespaceRoleRead("team"));
    await act(async () => {});
    expect(result.current).toMatchObject({ role: "writer", loading: false });
    let answer: (rows: MyNamespaceEntry[]) => void = () => {};
    listMine.mockImplementationOnce(() => new Promise((r) => (answer = r)));
    act(() => useStore.setState({ identity: { org: "acme", namespace: "team", agent: "loom-ui" } }));
    expect(result.current).toMatchObject({ role: null, loading: true });
    await act(async () => answer([row("team", "viewer")]));
    expect(result.current).toMatchObject({ role: "viewer", loading: false });
    expect(listMine).toHaveBeenLastCalledWith("acme");
  });

  it("is not loading before an org is chosen", () => {
    useStore.setState({ whoami: user(["USER"]), identity: null, myNamespaces: null });
    const { result } = renderHook(() => useNamespaceRoleRead("team"));
    expect(result.current).toMatchObject({ role: null, loading: false });
  });

  it("gives a scoped token the one line whichever of its own role and the grant limits it", () => {
    const line = `Needs writer on team. This token acts as viewer there: ${LIMITS}`;
    const scoped = (role: string) => ({ ...user([]), ns_roles: { team: role } });
    // Its own role (viewer) below the person's admin grant.
    useStore.setState({
      whoami: scoped("viewer"),
      identity: { org: "dev", namespace: "team", agent: "loom-ui" },
      myNamespaces: [{ ...row("team", "admin"), token_role: "viewer" }],
    });
    expect(renderHook(() => useWriterReason()).result.current("team")).toBe(line);
    // Its own role (admin) above the person's viewer grant.
    useStore.setState({
      whoami: scoped("admin"),
      myNamespaces: [{ ...row("team", "viewer"), token_role: "viewer" }],
    });
    expect(renderHook(() => useWriterReason()).result.current("team")).toBe(line);
    // A flat token keeps the grant line.
    useStore.setState({ whoami: user(["USER"]), myNamespaces: [row("team", "viewer")] });
    expect(renderHook(() => useWriterReason()).result.current("team")).toBe(
      "Needs writer on team. An admin of it can grant that.",
    );
  });

  it("reads nothing when the store already holds the rows", () => {
    signIn();
    useStore.setState({ myNamespaces: [row("team", "writer")] });
    const { result } = renderHook(() => useNamespaceRoleRead("team"));
    expect(result.current).toMatchObject({ role: "writer", loading: false });
    expect(listMine).not.toHaveBeenCalled();
  });
});
