import { act, renderHook } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { MyNamespaceEntry, WhoAmI } from "../api";
import { canWrite, needsRole, roleOnNamespace, resetNamespaceRoleCache, useNamespaceRoleRead } from "./namespaceRole";
import { useStore } from "./state";
import { useWriterReason } from "./callReason";
import { canEditGuide } from "./namespaceUpdate";

const LIMITS = "its own role, and any grant it acts within there, limit it.";

const listMine = vi.fn<(org: string) => Promise<MyNamespaceEntry[]>>();
vi.mock("../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api")>()),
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

describe("roleOnNamespace", () => {
  it("is unknown without whoami or a namespace", () => {
    expect(roleOnNamespace(null, [], "team")).toBeNull();
    expect(roleOnNamespace(user(["WRITER"]), [], "")).toBeNull();
  });

  it("auth off: the operator is admin everywhere", () => {
    expect(roleOnNamespace({ authenticated: false }, null, "local")).toBe("admin");
  });

  it("an admin claim the server admits past its claim wins before list_mine is even read", () => {
    expect(roleOnNamespace(user(["PLATFORM_ADMIN"]), null, "team")).toBe("admin");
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
    // So does one in a list whose token roles were read: the tab adds such a row for a
    // namespace a `*` claim's org reach opens (`lib/ownReach.ts`), which the gate was not
    // asked about and the claim covers.
    const reached = Object.assign([row("team-x", "jwt")], { token_roles_read: true });
    const starWriter: WhoAmI = { ...user(["WRITER"]), namespaces: ["*"], reads_org: true };
    expect(roleOnNamespace(starWriter, reached, "team-x")).toBe("writer");
    expect(roleOnNamespace(flat, Object.assign([row("shared", "jwt")], { token_roles_read: true }), "shared")).toBe(
      "admin",
    );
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
});

describe("canWrite", () => {
  it("locks only a known viewer", () => {
    expect(canWrite("viewer")).toBe(false);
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

  it("keeps a viewer, an unknown role and a personal collection reading", () => {
    expect(canEditGuide("viewer", "team")).toBe(false);
    expect(canEditGuide(null, "team")).toBe(false);
    expect(canEditGuide("admin", "col-me-alice")).toBe(false);
  });
});

describe("useNamespaceRoleRead", () => {
  afterEach(() => {
    resetNamespaceRoleCache();
    listMine.mockReset();
    useStore.setState({ whoami: null, identity: null, myNamespaces: null });
  });

  const signIn = () =>
    useStore.setState({
      whoami: user(["USER"]),
      identity: { org: "dev", namespace: "team", agent: "loom-ui" },
      myNamespaces: null,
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
