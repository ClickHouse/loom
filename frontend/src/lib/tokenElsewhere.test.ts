import { describe, expect, it, vi } from "vitest";
import { useRepositoryRoleRead } from "./useGrantRows";
import { act, renderHook, waitFor } from "../test/rtl";
import { useTrackerSources } from "../views/TrackerSources";
import { reachOrg } from "./ownReach";
import { getNamespace, listOrgNamespaces, listMine, type MyNamespaceEntry, storedToken, type WhoAmI } from "../api";
import { reloadPage } from "./navigation";
import { recoverMemberships } from "./recoverMemberships";
import { whoamiWhenReady } from "./session";
import { heldRole, isNamespaceAdmin } from "./role";
import { isMemoryNamespace, kindOf } from "./namespace";
import { canSeeReads, holdsAdminGrant } from "./namespaceUpdate";
import { invalidateShared, sharedMine } from "./sharedReads";
import { useStore } from "./state";
import { retrySignInCheck, tokenChangedElsewhere } from "./tokenElsewhere";

// Another tab signs the same person in again: their new whoami decides the page's roles,
// though the membership read after it fails.
vi.mock("../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api")>()),
  storedToken: vi.fn((): string | null => "same-person"),
  ownsToken: () => true,
  listTrackerSources: vi.fn(async () => ({ sources: [], self_service: false })),
  getNamespace: vi.fn(async () => ({ ...row("linked", "jwt"), active: true })),
  listOrgNamespaces: vi.fn(async () => ({ rows: [row("fresh", "jwt")], truncated: false })),
  listMine: vi.fn(async () => {
    throw new Error("list_mine is down");
  }),
}));
vi.mock("./navigation", async (importOriginal) => ({
  ...(await importOriginal<typeof import("./navigation")>()),
  reloadPage: vi.fn(),
}));
vi.mock("./session", async (importOriginal) => ({
  ...(await importOriginal<typeof import("./session")>()),
  whoamiWhenReady: vi.fn(async () => ({ authenticated: true, subject: "ada", org: "dev", roles: ["ADMIN"] })),
  sessionEndedNote: () => {},
}));

const row = (namespace: string, role: MyNamespaceEntry["role"]): MyNamespaceEntry => ({
  namespace,
  role,
  status: "active",
  kind: "memory",
  visibility: "private",
  description: "",
  joined_at: null,
  is_new: false,
});

describe("tokenChangedElsewhere", () => {
  it.each([
    "picker",
    "org list",
    "default kind",
    "default kind before retry",
    "restricted",
    "unknown",
    "standard before retry",
    "unknown before retry",
    "restricted before retry",
    "explicit viewer before retry",
  ] as const)("uses an org admin's reach only for confirmed standard memory (%s)", async (via) => {
    const saved = useStore.getState();
    const whoami = { authenticated: true, subject: "ada", org: "dev", roles: ["ORG_ADMIN"], reads_org: true };
    const listed = via !== "picker";
    const first = via.endsWith("before retry");
    const classification = via.startsWith("unknown")
      ? undefined
      : via.startsWith("restricted")
        ? "restricted"
        : "standard";
    const viewer = row("team", "viewer");
    if (via === "explicit viewer before retry") viewer.token_role = "viewer";
    const mine = vi.mocked(listMine).mockResolvedValueOnce(Object.assign([viewer], { token_roles_read: true }));
    const get = vi.mocked(getNamespace);
    if (!listed)
      get.mockResolvedValueOnce({ active: true, kind: "memory", classification } as NonNullable<
        Awaited<ReturnType<typeof getNamespace>>
      >);
    const list = vi.mocked(listOrgNamespaces);
    if (listed)
      list.mockResolvedValueOnce({
        rows: [
          {
            namespace: "team",
            kind: via.startsWith("default kind") ? "" : "memory",
            owner_email: "",
            description: "",
            tags: [],
            visibility: "private",
            classification,
          },
        ],
        truncated: false,
      });
    try {
      invalidateShared();
      useStore.setState({
        identity: { org: "dev", namespace: "open", agent: "loom-ui" },
        whoami,
        sessionExpired: false,
        reachRefused: listed ? null : "team",
        reachedNamespaces: [],
        orgNamespaces: [],
        myNamespaces: first
          ? Object.assign([], { denied: new Set(["team"]), listUnread: true, token_roles_read: false })
          : Object.assign([row("team", "viewer")], { grantOnly: new Set(["team"]) }),
      });
      if (first) {
        await reachOrg("dev");
        expect(heldRole(whoami, useStore.getState().myNamespaces, "team")).toBe("none");
      }
      await recoverMemberships("dev");
      if (listed && !first) {
        const shared = sharedMine("dev");
        const listing = reachOrg("dev");
        const retry = recoverMemberships("dev");
        await Promise.all([listing, retry]);
        expect(sharedMine("dev")).toBe(shared);
        await recoverMemberships("dev");
      }
      expect(heldRole(whoami, useStore.getState().myNamespaces, "team")).toBe(
        classification === "standard" && !viewer.token_role ? "admin" : "viewer",
      );
    } finally {
      invalidateShared();
      mine.mockReset();
      get.mockReset();
      list.mockReset();
      useStore.setState(saved);
    }
  });

  it.each(["viewer", "writer", "no grant", "failed read", "later admin"] as const)(
    "retains only the restriction across renewal on another namespace (%s)",
    async (outcome) => {
      const saved = useStore.getState();
      const admin = {
        authenticated: true,
        subject: "ada",
        org: "dev",
        roles: ["ORG_ADMIN"],
        namespaces: ["team", "open"],
        reads_org: true,
      };
      const verify = vi.mocked(whoamiWhenReady).mockResolvedValue({ ...admin });
      const mine = vi.mocked(listMine);
      const get = vi
        .mocked(getNamespace)
        .mockResolvedValueOnce({ active: true, classification: "standard" } as NonNullable<
          Awaited<ReturnType<typeof getNamespace>>
        >);
      const during: string[] = [];
      const held = () => heldRole(useStore.getState().whoami!, useStore.getState().myNamespaces, "team");
      mine.mockImplementationOnce(async () => {
        during.push(held() ?? "unknown");
        if (outcome === "failed read") throw new Error("offline");
        const fresh = outcome === "no grant" ? [] : [row("team", outcome === "later admin" ? "admin" : outcome)];
        return Object.assign([...fresh, row("open", "admin")], { token_roles_read: true });
      });
      try {
        invalidateShared();
        useStore.setState({
          identity: { org: "dev", namespace: "open", agent: "loom-ui" },
          whoami: admin,
          sessionExpired: false,
          deniedNamespace: null,
          reachRefused: null,
          reachedNamespaces: [],
          linkOpened: null,
          myNamespaces: Object.assign([row("team", "viewer"), row("open", "admin")], { grantOnly: new Set(["team"]) }),
        });
        await tokenChangedElsewhere("same-person", null);
        expect(during).toEqual(["none"]);
        act(() => useStore.getState().setIdentity({ org: "dev", namespace: "team", agent: "loom-ui" }));
        expect(held()).toBe(
          outcome === "no grant" || outcome === "failed read" ? "none" : outcome === "later admin" ? "admin" : outcome,
        );
      } finally {
        invalidateShared();
        mine.mockReset();
        verify.mockReset();
        get.mockReset();
        useStore.setState(saved);
      }
    },
  );
  it.each(["code", "qa", "tracker"] as const)(
    "keeps the reference kind on a failed grant check for %s",
    async (kind) => {
      const saved = useStore.getState();
      const who = { authenticated: true, subject: "ada", org: "dev", roles: ["USER"], ns_roles: { team: "viewer" } };
      const verify = vi.mocked(whoamiWhenReady).mockResolvedValue({ ...who });
      const mine = vi.mocked(listMine).mockRejectedValue(new Error("offline"));
      try {
        invalidateShared();
        useStore.setState({
          identity: { org: "dev", namespace: "team", agent: "loom-ui" },
          whoami: who,
          sessionExpired: false,
          deniedNamespace: null,
          reachRefused: null,
          reachedNamespaces: [],
          myNamespaces: [{ ...row("team", "viewer"), kind, token_role: "viewer" }],
        });
        for (let i = 0; i < 2; i++) {
          await tokenChangedElsewhere("same-person", null);
          const rows = useStore.getState().myNamespaces;
          expect(isMemoryNamespace("team", rows)).toBe(false);
          expect(kindOf("team", rows)).toBe(kind);
          expect(heldRole(who, rows, "team")).toBe("none");
        }
        useStore.getState().setMyNamespaces([row("team", "viewer")]);
        expect(isMemoryNamespace("team", useStore.getState().myNamespaces)).toBe(true);
      } finally {
        useStore.getState().setMyNamespaces([]);
        invalidateShared();
        verify.mockReset();
        mine.mockReset();
        useStore.setState(saved);
      }
    },
  );

  it.each([
    ["admin", "admin"],
    ["writer", "writer"],
    ["viewer", "viewer"],
    ["mixed", "admin"],
    ["named", "none"],
    ["restricted", "none"],
    ["unclassified", "none"],
    ["repository", "none"],
    ["limited", "viewer"],
    ["delegated", "none"],
    ["scoped", "none"],
    ["platform", "none"],
    ["retry", "admin"],
    ["retry named", "viewer"],
    ["retry restricted", "viewer"],
  ] as const)("checks the renewed wildcard role on the linked namespace (%s)", async (mode, expected) => {
    const saved = useStore.getState();
    const prior = { authenticated: true, subject: "ada", org: "dev", roles: ["VIEWER"], namespaces: ["team"] };
    const next: WhoAmI = {
      ...prior,
      roles: [
        mode === "platform" ? "PLATFORM_ADMIN" : mode === "writer" ? "WRITER" : mode === "viewer" ? "VIEWER" : "ADMIN",
      ],
      namespaces: mode === "mixed" ? ["*", "other"] : mode.endsWith("named") ? ["*", "team"] : ["*"],
      reads_org: true,
      ...(mode === "delegated" ? { delegated: true } : {}),
      ...(mode === "scoped" ? { ns_roles: { other: "viewer" } } : {}),
    };
    const verify = vi.mocked(whoamiWhenReady).mockResolvedValue(next);
    const get = vi.mocked(getNamespace).mockResolvedValue({
      active: true,
      kind: mode === "repository" ? "code" : "memory",
      classification: mode === "unclassified" ? undefined : mode.endsWith("restricted") ? "restricted" : "standard",
    } as NonNullable<Awaited<ReturnType<typeof getNamespace>>>);
    const earlier = { ...row("team", "jwt"), token_role: "viewer" as const };
    const rows = Object.assign(
      mode === "limited"
        ? [{ ...row("team", "admin"), token_role: "viewer" as const }]
        : mode.startsWith("retry")
          ? [row("team", "viewer")]
          : [],
      {
        token_roles_read: true,
      },
    );
    const mine = vi.mocked(listMine).mockResolvedValue(rows);
    try {
      invalidateShared();
      useStore.setState({
        identity: { org: "dev", namespace: "team", agent: "loom-ui" },
        whoami: prior,
        sessionExpired: false,
        deniedNamespace: null,
        reachRefused: null,
        reachedNamespaces: [],
        orgNamespaces: [],
        myNamespaces: Object.assign([earlier], { token_roles_read: true }),
      });
      if (mode.startsWith("retry")) {
        useStore.setState({ whoami: next, reachRefused: "team" });
        await recoverMemberships("dev");
      } else {
        await tokenChangedElsewhere("same-person", null);
      }
      expect(get).toHaveBeenCalledWith({ org: "dev", namespace: "team" });
      expect(heldRole(next, useStore.getState().myNamespaces, "team")).toBe(expected);
      await recoverMemberships("dev");
      expect(heldRole(next, useStore.getState().myNamespaces, "team")).toBe(expected);
    } finally {
      invalidateShared();
      verify.mockReset();
      mine.mockReset();
      get.mockReset();
      useStore.setState(saved);
    }
  });

  it.each([
    ["VIEWER", "renew", "standard", "admin"],
    ["WRITER", "renew", "standard", "admin"],
    ["VIEWER", "offline", "standard", "admin"],
    ["WRITER", "retry", "standard", "admin"],
    ["WRITER", "partial", "standard", "admin"],
    ["VIEWER", "partial", "standard", "admin"],
    ["WRITER", "partial", "restricted", "writer"],
    ["VIEWER", "partial", undefined, "viewer"],
    ["VIEWER", "named", "standard", "admin"],
    ["WRITER", "named", "standard", "admin"],
    ["WRITER", "named", "restricted", "writer"],
    ["WRITER", "named", undefined, "writer"],
    ["VIEWER", "picker", "standard", "admin"],
    ["WRITER", "picker", "standard", "admin"],
    ["WRITER", "picker", "restricted", "writer"],
    ["VIEWER", "picker", undefined, "viewer"],
    ["VIEWER", "refused", "standard", "none"],
    ["WRITER", "no grant", "standard", "none"],
    ["VIEWER", "renew", "restricted", "viewer"],
    ["WRITER", "retry", "restricted", "writer"],
    ["VIEWER", "renew", undefined, "viewer"],
  ] as const)(
    "checks the current role with a direct grant (%s, %s, %s)",
    async (claim, path, classification, expected) => {
      const saved = useStore.getState();
      const account = { authenticated: true, subject: "ada", org: "dev" };
      const prior = { ...account, roles: ["USER"], ns_roles: { team: "viewer" } };
      const named = path === "named" || path === "picker" || path === "refused" || path === "no grant";
      const next = {
        ...account,
        roles: [claim],
        namespaces: named ? ["team"] : ["*", "team", "extra"],
        reads_org: !named,
      };
      const verify = vi.mocked(whoamiWhenReady).mockResolvedValue(next);
      const get = vi
        .mocked(getNamespace)
        .mockResolvedValue({ active: true, kind: "memory", classification } as NonNullable<
          Awaited<ReturnType<typeof getNamespace>>
        >);
      const mine = vi
        .mocked(listMine)
        .mockImplementation(async () => Object.assign([row("team", "admin")], { token_roles_read: true }));
      try {
        invalidateShared();
        useStore.setState({
          identity: { org: "dev", namespace: "team", agent: "loom-ui" },
          whoami: path === "retry" || path === "picker" ? next : prior,
          sessionExpired: false,
          deniedNamespace: null,
          reachRefused: path === "retry" ? "team" : null,
          reachedNamespaces: [],
          orgNamespaces: [],
          myNamespaces: [{ ...row("team", "admin"), token_role: "viewer" }],
        });
        if (path === "offline") mine.mockRejectedValueOnce(new Error("offline"));
        if (path === "refused") get.mockResolvedValue(null);
        if (path === "no grant") mine.mockImplementation(async () => Object.assign([], { token_roles_read: true }));
        if (path === "partial") {
          const partial = async () =>
            Object.assign([row("team", "admin"), row("extra", "jwt")], { token_roles_read: false });
          mine.mockImplementationOnce(partial).mockImplementationOnce(partial);
        }
        if (path === "picker") {
          const token_role = claim === "VIEWER" ? "viewer" : "writer";
          useStore.setState({
            myNamespaces: Object.assign([{ ...row("team", "jwt"), token_role } satisfies MyNamespaceEntry], {
              token_roles_read: true,
            }),
          });
        } else if (path !== "retry") await tokenChangedElsewhere("same-person", null);
        if (path === "partial") {
          expect(heldRole(next, useStore.getState().myNamespaces, "team")).toBe("none");
          invalidateShared();
          await recoverMemberships("dev");
          invalidateShared();
        }
        if (path === "offline" || path === "partial")
          expect(heldRole(next, useStore.getState().myNamespaces, "team")).toBe("none");
        if (path !== "renew" && path !== "named") await recoverMemberships("dev");
        expect(heldRole(next, useStore.getState().myNamespaces, "team")).toBe(expected);
        invalidateShared();
        await recoverMemberships("dev");
        expect(heldRole(next, useStore.getState().myNamespaces, "team")).toBe(expected);
      } finally {
        invalidateShared();
        verify.mockReset();
        mine.mockReset();
        get.mockReset();
        useStore.setState(saved);
      }
    },
  );

  it.each([
    ["missing", "standard", "admin", "none"],
    ["refused", "standard", "admin", "none"],
    ["standard", "restricted", "viewer", "admin"],
    ["restricted", "standard", "admin", "viewer"],
    ["timeout", "standard", "admin", "none"],
    ["standard", "refused", "none", "admin"],
  ] as const)(
    "checks the current grant after leaving a refused link (%s, %s)",
    async (old, current, teamRole, oldRole) => {
      const saved = useStore.getState();
      const token = {
        authenticated: true,
        subject: "ada",
        org: "dev",
        roles: ["VIEWER"],
        namespaces: ["*", "team", "old"],
        reads_org: true,
      };
      const identity = { org: "dev", namespace: "team", agent: "loom-ui" };
      const get = vi
        .mocked(getNamespace)
        .mockReset()
        .mockImplementation(async ({ namespace }) => {
          const classification = namespace === "old" ? old : current;
          if (classification === "timeout") throw new Error("offline");
          if (classification === "refused" || classification === "missing") return null;
          return { active: true, kind: "memory", classification } as NonNullable<
            Awaited<ReturnType<typeof getNamespace>>
          >;
        });
      const mine = vi
        .mocked(listMine)
        .mockReset()
        .mockImplementation(async () =>
          Object.assign([row("team", "admin"), ...(old === "missing" ? [] : [row("old", "admin")])], {
            token_roles_read: true,
          }),
        );
      try {
        invalidateShared();
        useStore.setState({
          identity,
          whoami: token,
          sessionExpired: false,
          deniedNamespace: "old",
          reachRefused: "old",
          reachedNamespaces: [],
          orgNamespaces: [],
          myNamespaces: [{ ...row("team", "jwt"), token_role: "viewer" }],
        });
        useStore.getState().setIdentity(identity);
        expect(useStore.getState().deniedNamespace).toBeNull();
        const both = await Promise.all([recoverMemberships("dev"), recoverMemberships("dev")]);
        expect(heldRole(token, useStore.getState().myNamespaces, "team")).toBe(teamRole);
        for (const answer of both) {
          expect(heldRole(token, answer, "team")).toBe(teamRole);
          expect(heldRole(token, answer, "old")).toBe(oldRole);
        }
        expect(get.mock.calls.map(([arg]) => arg.namespace).sort()).toEqual(
          old === "missing" ? ["team"] : ["old", "team"],
        );
        expect(mine).toHaveBeenCalledTimes(1);
        invalidateShared();
        await recoverMemberships("dev");
        expect(heldRole(token, useStore.getState().myNamespaces, "team")).toBe(teamRole);
        expect(heldRole(token, useStore.getState().myNamespaces, "old")).toBe(oldRole);
      } finally {
        invalidateShared();
        get.mockReset();
        mine.mockReset();
        useStore.setState(saved);
      }
    },
  );

  it.each(["named", "linked"] as const)(
    "uses the confirmed standard namespace and its current list (%s)",
    async (mode) => {
      const saved = useStore.getState();
      const prior = {
        authenticated: true,
        subject: "ada",
        org: "dev",
        roles: ["USER"],
        ns_roles: { team: "viewer", other: "writer" },
      };
      const admin = {
        authenticated: true,
        subject: "ada",
        org: "dev",
        roles: ["ORG_ADMIN"],
        reads_org: true,
        namespaces: [mode === "linked" ? "open" : "team"],
      };
      const verify = vi.mocked(whoamiWhenReady).mockResolvedValue(admin);
      const get = vi
        .mocked(getNamespace)
        .mockResolvedValue({ active: true, kind: "memory", classification: "standard" } as NonNullable<
          Awaited<ReturnType<typeof getNamespace>>
        >);
      const mine = vi
        .mocked(listMine)
        .mockResolvedValue(Object.assign([row("team", "viewer"), row("open", "admin")], { token_roles_read: true }));
      try {
        invalidateShared();
        useStore.setState({
          identity: { org: "dev", namespace: "team", agent: "loom-ui" },
          whoami: prior,
          sessionExpired: false,
          deniedNamespace: mode === "linked" ? "team" : null,
          reachRefused: mode === "linked" ? "team" : null,
          reachedNamespaces: [],
          myNamespaces: [
            { ...row("team", "viewer"), token_role: "viewer" },
            { ...row("other", "writer"), token_role: "writer" },
          ],
        });
        await tokenChangedElsewhere("same-person", null);
        const rows = useStore.getState().myNamespaces;
        expect(rows?.map((r) => r.namespace)).toEqual(["team", "open"]);
        expect(heldRole(admin, rows, "team")).toBe("admin");
        expect(heldRole(admin, rows, "other")).toBe("none");
      } finally {
        invalidateShared();
        verify.mockReset();
        mine.mockReset();
        get.mockReset();
        useStore.setState(saved);
      }
    },
  );

  it.each(["retry", "named viewer"] as const)("keeps limits from a boot refusal across renewal (%s)", async (mode) => {
    const saved = useStore.getState();
    const prior = {
      authenticated: true,
      subject: "ada",
      org: "dev",
      roles: ["ORG_ADMIN"],
      namespaces: ["open"],
      reads_org: true,
    };
    const next = {
      ...prior,
      namespaces: ["open", "team"],
      roles: [mode === "retry" ? "ORG_ADMIN" : "VIEWER"],
      reads_org: mode === "retry",
    };
    const verify = vi.mocked(whoamiWhenReady).mockResolvedValue(next);
    const get = vi
      .mocked(getNamespace)
      .mockResolvedValue({ active: true, kind: "memory", classification: "standard" } as NonNullable<
        Awaited<ReturnType<typeof getNamespace>>
      >);
    const mine = vi.mocked(listMine).mockResolvedValue(
      Object.assign([row("open", "viewer"), row("team", mode === "retry" ? "viewer" : "admin")], {
        token_roles_read: true,
      }),
    );
    try {
      invalidateShared();
      useStore.setState({
        identity: { org: "dev", namespace: "open", agent: "loom-ui" },
        whoami: prior,
        sessionExpired: false,
        deniedNamespace: null,
        reachRefused: "team",
        reachedNamespaces: [],
        myNamespaces: [row("open", "viewer")],
      });
      if (mode === "retry") verify.mockRejectedValueOnce(new Error("offline"));
      await tokenChangedElsewhere("same-person", null);
      if (mode === "retry") await retrySignInCheck();
      expect(heldRole(next, useStore.getState().myNamespaces, "team")).toBe("viewer");
    } finally {
      invalidateShared();
      verify.mockReset();
      mine.mockReset();
      get.mockReset();
      useStore.setState(saved);
    }
  });

  it("keeps a denied link retryable when renewal reaches it but cannot read the grant", async () => {
    const saved = useStore.getState();
    const admin = {
      authenticated: true,
      subject: "ada",
      org: "dev",
      roles: ["ORG_ADMIN"],
      namespaces: ["team"],
      reads_org: true,
    };
    const verify = vi.mocked(whoamiWhenReady).mockResolvedValue({ ...admin });
    const mine = vi.mocked(listMine).mockRejectedValueOnce(new Error("offline"));
    const get = vi
      .mocked(getNamespace)
      .mockResolvedValue({ active: true, classification: "restricted" } as NonNullable<
        Awaited<ReturnType<typeof getNamespace>>
      >);
    try {
      invalidateShared();
      useStore.setState({
        identity: { org: "dev", namespace: "", agent: "loom-ui" },
        whoami: admin,
        sessionExpired: false,
        deniedNamespace: "team",
        reachRefused: "team",
        reachedNamespaces: [],
        myNamespaces: Object.assign([], { denied: new Set(["team"]) }),
      });
      await tokenChangedElsewhere("same-person", null);
      expect(useStore.getState().myNamespaces).toHaveProperty("reachUnread", "team");
      expect(heldRole(admin, useStore.getState().myNamespaces, "team")).toBe("none");
      mine.mockResolvedValueOnce(Object.assign([row("team", "viewer")], { token_roles_read: true }));
      await recoverMemberships("dev");
      expect(heldRole(admin, useStore.getState().myNamespaces, "team")).toBe("viewer");
    } finally {
      invalidateShared();
      mine.mockReset();
      verify.mockReset();
      get.mockReset();
      useStore.setState(saved);
    }
  });

  it.each([
    ["VIEWER", "admin", "viewer"],
    ["WRITER", "admin", "writer"],
    ["ADMIN", "viewer", "viewer"],
    ["VIEWER", "writer", "viewer"],
  ] as const)("limits a restricted %s token to its claim and %s grant", async (role, grant, expected) => {
    const saved = useStore.getState();
    const token = {
      authenticated: true,
      subject: "ada",
      org: "dev",
      roles: [role],
      namespaces: ["team"],
      reads_org: false,
    };
    const mine = vi
      .mocked(listMine)
      .mockResolvedValueOnce(Object.assign([row("team", grant)], { token_roles_read: true }));
    try {
      invalidateShared();
      useStore.setState({
        identity: { org: "dev", namespace: "team", agent: "loom-ui" },
        whoami: token,
        sessionExpired: false,
        deniedNamespace: null,
        reachRefused: null,
        reachedNamespaces: [],
        myNamespaces: Object.assign([row("team", "jwt")], { token_roles_read: true }),
      });
      await recoverMemberships("dev");
      expect(heldRole(token, useStore.getState().myNamespaces, "team")).toBe(expected);
    } finally {
      invalidateShared();
      mine.mockReset();
      useStore.setState(saved);
    }
  });

  it.each(["viewer", "writer", "unavailable"] as const)(
    "limits renewed access to the confirmed restricted grant (%s)",
    async (role) => {
      const saved = useStore.getState();
      const admin = {
        authenticated: true,
        subject: "ada",
        org: "dev",
        roles: ["ORG_ADMIN"],
        namespaces: ["team"],
        reads_org: true,
      };
      const verify = vi.mocked(whoamiWhenReady).mockResolvedValue(admin);
      const get = vi
        .mocked(getNamespace)
        .mockResolvedValueOnce({ active: true, classification: "restricted" } as NonNullable<
          Awaited<ReturnType<typeof getNamespace>>
        >);
      const mine = vi.mocked(listMine);
      const grant = Object.assign([row("team", role === "writer" ? "writer" : "viewer")], { token_roles_read: true });
      const held = () => heldRole(admin, useStore.getState().myNamespaces, "team");
      const during: string[] = [];
      mine.mockImplementationOnce(async () => {
        during.push(held() ?? "unknown");
        if (role === "unavailable") throw new Error("offline");
        return grant;
      });
      try {
        invalidateShared();
        useStore.setState({
          identity: { org: "dev", namespace: "team", agent: "loom-ui" },
          whoami: admin,
          sessionExpired: false,
          deniedNamespace: null,
          linkOpened: "team",
          myNamespaces: Object.assign([row("team", "viewer")], { grantOnly: new Set(["team"]) }),
        });
        await tokenChangedElsewhere("same-person", null);
        expect(held()).toBe(role === "unavailable" ? "none" : role);
        expect(during).toEqual(["none"]);
        mine.mockResolvedValueOnce(grant);
        invalidateShared();
        await recoverMemberships("dev");
        expect(held()).toBe(grant[0].role);
      } finally {
        invalidateShared();
        mine.mockReset();
        verify.mockReset();
        get.mockReset();
        useStore.setState(saved);
      }
    },
  );

  it.each(["identity", "failure", "automatic retry", "manual retry", "membership"])(
    "verifies a session renewed during %s before restoring access",
    async (when) => {
      vi.useFakeTimers();
      const saved = useStore.getState();
      let token = "same-person";
      const readToken = vi.mocked(storedToken).mockImplementation(() => token);
      const previous = { authenticated: true, subject: "ada", org: "dev", roles: ["ADMIN"] };
      const viewer = { ...previous, roles: ["USER"], ns_roles: { team: "viewer" } };
      const checked: string[] = [];
      const verify = vi.mocked(whoamiWhenReady).mockImplementation(async () => {
        checked.push(token);
        if (token === "renewed") return viewer;
        if (when === "identity" || when === "failure") token = "renewed";
        if (when !== "identity" && when !== "membership") throw new Error("down");
        return previous;
      });
      const mine = vi
        .mocked(listMine)
        .mockClear()
        .mockImplementation(async () => {
          if (when === "membership" && token !== "renewed") {
            token = "renewed";
            return [row("team", "admin")];
          }
          return [row("team", "viewer")];
        });
      try {
        useStore.setState({
          identity: { org: "dev", namespace: "team", agent: "loom-ui" },
          whoami: previous,
          myNamespaces: [row("team", "admin")],
          sessionExpired: false,
        });
        await tokenChangedElsewhere(token, null);
        if (when.endsWith("retry")) {
          expect(useStore.getState().myNamespaces).toBeNull();
          token = "renewed";
          if (when === "manual retry") await retrySignInCheck();
          else await vi.advanceTimersByTimeAsync(30_000);
        }
        expect(checked).toEqual(["same-person", "renewed"]);
        expect(useStore.getState().whoami).toBe(viewer);
        expect(useStore.getState().myNamespaces).toEqual([row("team", "viewer")]);
        expect(mine).toHaveBeenCalledTimes(when === "membership" ? 2 : 1);
        await expect(recoverMemberships("dev")).resolves.toEqual([row("team", "viewer")]);
        expect(retrySignInCheck()).toBeUndefined();
        expect(vi.getTimerCount()).toBe(0);
      } finally {
        vi.useRealTimers();
        verify.mockReset();
        mine.mockReset();
        readToken.mockReset();
        invalidateShared();
        useStore.setState(saved);
      }
    },
  );

  it("blocks management from an old grant while verifying a scoped sign-in", async () => {
    const saved = useStore.getState();
    const who = { authenticated: true, org: "dev", subject: "ada", ns_roles: { team: "viewer" } };
    const hasAccess = () => holdsAdminGrant(useStore.getState().whoami, { role: "admin" }, null, "team");
    const verify = vi.mocked(whoamiWhenReady).mockRejectedValueOnce(new Error("offline")).mockResolvedValueOnce(who);
    const mine = vi.mocked(listMine).mockResolvedValueOnce([{ ...row("team", "admin"), token_role: "viewer" }]);
    try {
      useStore.setState({
        whoami: who,
        identity: { org: "dev", namespace: "team", agent: "loom-ui" },
        sessionExpired: false,
      });
      expect(hasAccess()).toBe(false);
      await tokenChangedElsewhere("same-person", null);
      expect(hasAccess()).toBe(false);
      await retrySignInCheck();
      expect(hasAccess()).toBe(false);
    } finally {
      verify.mockReset();
      mine.mockReset();
      invalidateShared();
      useStore.setState(saved);
    }
  });

  it.each(["automatic", "manual"])("checks the org opened in this tab on %s retry", async (how) => {
    vi.useFakeTimers();
    const admin = { authenticated: true, subject: "ada", org: "home", roles: ["PLATFORM_ADMIN"] };
    const verify = vi.mocked(whoamiWhenReady).mockRejectedValueOnce(new Error("down")).mockResolvedValueOnce(admin);
    const mine = vi
      .mocked(listMine)
      .mockClear()
      .mockImplementation(async (org) => [row("team", org === "other" ? "viewer" : "admin")]);
    const saved = useStore.getState();
    try {
      sessionStorage.setItem("loom_opened_org_v1", "other");
      useStore.setState({
        identity: { org: "other", namespace: "team", agent: "loom-ui" },
        whoami: admin,
        myNamespaces: [row("team", "viewer")],
        sessionExpired: false,
      });
      await tokenChangedElsewhere("same-person", null);
      expect(useStore.getState().myNamespaces).toBeNull();
      if (how === "manual") await retrySignInCheck();
      else await vi.advanceTimersByTimeAsync(30_000);
      expect(mine.mock.calls.map(([org]) => org)).toEqual(["other"]);
      expect(useStore.getState().myNamespaces?.[0].role).toBe("viewer");
    } finally {
      sessionStorage.removeItem("loom_opened_org_v1");
      vi.useRealTimers();
      mine.mockReset();
      verify.mockReset();
      invalidateShared();
      useStore.setState(saved);
    }
  });

  it.each(["cached allow", "cached denial", "cached timeout", "renewal", "fallback"])(
    "rechecks a refused link on %s",
    async (mode) => {
      const saved = useStore.getState();
      const admin = {
        authenticated: true,
        subject: "ada",
        org: "dev",
        roles: ["ADMIN"],
        namespaces: ["*"],
        reads_org: true,
      };
      const verify = vi.mocked(whoamiWhenReady).mockResolvedValue(admin);
      const mine = vi
        .mocked(listMine)
        .mockClear()
        .mockImplementation(async () => Object.assign([row("team", "viewer")], { token_roles_read: true }));
      const get = vi.mocked(getNamespace).mockClear();
      invalidateShared();
      useStore.setState({
        identity: { org: "dev", namespace: "team", agent: "loom-ui" },
        whoami: admin,
        linkOpened: "team",
        deniedNamespace: null,
        reachRefused: null,
        myNamespaces: [row("team", "admin")],
        sessionExpired: false,
      });
      const role = () => {
        const now = useStore.getState();
        return heldRole(now.whoami!, now.myNamespaces, "team");
      };
      try {
        get.mockResolvedValueOnce(null);
        await tokenChangedElsewhere("same-person", null);
        expect(role()).toBe("none");
        expect(useStore.getState().deniedNamespace).toBe("team");
        if (mode.startsWith("cached")) {
          const allow = mode === "cached allow";
          if (allow) get.mockResolvedValueOnce(null);
          await recoverMemberships("dev");
          expect(role()).toBe(allow ? "none" : "viewer");
          const prior = useStore.getState().myNamespaces;
          if (mode === "cached timeout") get.mockRejectedValueOnce(new Error("timeout"));
          else if (!allow) get.mockResolvedValueOnce(null);
          const [reopened, joined] = await Promise.all([recoverMemberships("dev"), recoverMemberships("dev")]);
          expect(joined).toEqual(reopened);
          expect(get).toHaveBeenCalledTimes(3);
          expect(mine).toHaveBeenCalledTimes(1);
          expect(role()).toBe(allow ? "viewer" : "none");
          expect(heldRole(admin, reopened, "team")).toBe(role());
          expect(useStore.getState().myNamespaces).not.toBe(prior);
          if (mode === "cached timeout") {
            expect(reopened).toHaveProperty("reachUnread", "team");
            await recoverMemberships("dev");
            expect(role()).toBe("viewer");
            expect(useStore.getState().myNamespaces).not.toHaveProperty("reachUnread", "team");
          } else expect(reopened).not.toHaveProperty("reachUnread", "team");
        } else {
          if (mode === "fallback")
            useStore.getState().bootIdentity({ org: "dev", namespace: "fallback", agent: "loom-ui" }, "team");
          get.mockResolvedValueOnce(null);
          await tokenChangedElsewhere("same-person", null);
          expect(get).toHaveBeenLastCalledWith({ org: "dev", namespace: "team" });
          expect(get).toHaveBeenCalledTimes(2);
          expect(useStore.getState()).toMatchObject({ deniedNamespace: "team", reachRefused: "team" });
          expect(role()).toBe("none");
        }
      } finally {
        invalidateShared();
        get.mockReset();
        mine.mockReset();
        verify.mockReset();
        useStore.setState(saved);
      }
    },
  );

  it.each(["denied", "named denial", "unavailable", "changed link"])(
    "withholds the replacement admin role until the link is checked (%s)",
    async (result) => {
      vi.useFakeTimers();
      const saved = useStore.getState();
      const admin = {
        authenticated: true,
        subject: "ada",
        org: "dev",
        roles: [result === "named denial" ? "ORG_ADMIN" : "ADMIN"],
        namespaces: [result === "named denial" ? "team" : "*"],
        reads_org: true,
      };
      const verify = vi.mocked(whoamiWhenReady).mockResolvedValue(admin);
      const mine = vi.mocked(listMine).mockClear().mockResolvedValue([]);
      const reload = vi.mocked(reloadPage).mockClear();
      const seen: (string[] | undefined)[] = [];
      const get = vi
        .mocked(getNamespace)
        .mockClear()
        .mockImplementationOnce(async () => {
          seen.push(useStore.getState().whoami?.roles);
          if (result === "changed link")
            useStore.getState().bootIdentity({ org: "dev", namespace: "next", agent: "loom-ui" }, null, "next");
          if (result === "unavailable") throw new Error("offline");
          return null;
        });
      try {
        useStore.setState({
          identity: { org: "dev", namespace: "team", agent: "loom-ui" },
          whoami: admin,
          linkOpened: "team",
          myNamespaces:
            result === "named denial"
              ? Object.assign([{ ...row("team", "jwt"), token_role: null }], { token_roles_read: true })
              : [row("team", "admin")],
          sessionExpired: false,
        });
        await tokenChangedElsewhere("same-person", null);
        expect(seen).toEqual([undefined]);
        if (result === "denied" || result === "named denial") {
          const check = useStore.getState();
          expect(reload).not.toHaveBeenCalled();
          expect(check).toMatchObject({ deniedNamespace: "team", reachRefused: "team", linkOpened: null });
          expect(check.identity?.namespace).not.toBe("team");
          expect(heldRole(check.whoami!, check.myNamespaces, "team")).toBe("none");
          expect(mine).not.toHaveBeenCalled();
          mine.mockResolvedValueOnce(Object.assign([row("team", "jwt")], { token_roles_read: false }));
          const partial = await recoverMemberships("dev");
          expect(heldRole(check.whoami!, partial, "team")).toBe("none");
          invalidateShared();
          get.mockResolvedValueOnce(null);
          const direct = () => Object.assign([row("team", "viewer")], { token_roles_read: true });
          mine.mockResolvedValueOnce(direct());
          const denied = await recoverMemberships("dev");
          expect(heldRole(check.whoami!, denied, "team")).toBe("none");
          expect(get).toHaveBeenCalledTimes(2);
          invalidateShared();
          mine.mockResolvedValueOnce(direct());
          const allowed = await recoverMemberships("dev");
          expect(heldRole(check.whoami!, allowed, "team")).toBe("viewer");
          expect(get).toHaveBeenCalledTimes(3);
        } else {
          if (result === "unavailable") {
            expect(useStore.getState().whoami?.roles).toBeUndefined();
            await retrySignInCheck();
          }
          const target = result === "unavailable" ? "team" : "next";
          expect(reload).not.toHaveBeenCalled();
          expect(get).toHaveBeenLastCalledWith({ org: "dev", namespace: target });
          expect(useStore.getState().whoami).toBe(admin);
          expect(useStore.getState().myNamespaces?.map((m) => m.namespace)).toEqual([target]);
        }
      } finally {
        get.mockReset();
        verify.mockReset();
        mine.mockReset();
        vi.useRealTimers();
        invalidateShared();
        useStore.setState(saved);
      }
    },
  );

  it.each(["picker", "tracker"])(
    "keeps a valid membership read in a different org when the %s refreshes",
    async (panel) => {
      const saved = useStore.getState();
      const admin = { authenticated: true, subject: "ada", org: "dev", roles: ["PLATFORM_ADMIN"] };
      const repo = [row("code-app", "admin")];
      const local = [row("team", "viewer")];
      let answer!: (rows: MyNamespaceEntry[]) => void;
      const waiting = new Promise<MyNamespaceEntry[]>((resolve) => {
        answer = resolve;
      });
      const mine = vi
        .mocked(listMine)
        .mockImplementation((org) => (org === "other" ? waiting : Promise.resolve(local)));
      try {
        useStore.setState({
          identity: { org: "dev", namespace: "team", agent: "loom-ui" },
          whoami: admin,
          myNamespaces: null,
          sessionExpired: false,
        });
        const other = sharedMine("other");
        if (panel === "tracker") {
          const tracker = renderHook(() => useTrackerSources("dev"));
          await act(() => tracker.result.current.refresh());
          tracker.unmount();
        } else {
          await recoverMemberships("dev");
        }
        answer(repo);
        await expect(other).resolves.toBe(repo);
        expect(useStore.getState().myNamespaces).toBe(local);
      } finally {
        answer(repo);
        mine.mockReset();
        invalidateShared();
        useStore.setState(saved);
      }
    },
  );

  it("limits repeated session renewals and can retry after they settle", async () => {
    const saved = useStore.getState();
    vi.useFakeTimers();
    let token = "same-person";
    const read = vi.mocked(storedToken).mockImplementation(() => token);
    const who = { authenticated: true, subject: "ada", org: "dev", roles: ["USER"] };
    let attempts = 0;
    const verify = vi.mocked(whoamiWhenReady).mockImplementation(async () => {
      if (++attempts <= 2) token = `changed-${attempts}`;
      return who;
    });
    const mine = vi.mocked(listMine).mockClear().mockResolvedValue([]);
    try {
      useStore.setState({
        identity: { org: "dev", namespace: "team", agent: "loom-ui" },
        whoami: who,
        sessionExpired: false,
      });
      await tokenChangedElsewhere(token, null);
      expect(attempts).toBe(2);
      expect(useStore.getState().whoami?.roles).toBeUndefined();
      expect(mine).not.toHaveBeenCalled();
      await retrySignInCheck();
      expect(attempts).toBe(3);
      expect(useStore.getState().whoami).toBe(who);
      expect(mine).toHaveBeenCalledTimes(1);
      expect(vi.getTimerCount()).toBe(0);
    } finally {
      mine.mockReset();
      verify.mockReset();
      read.mockReset();
      vi.useRealTimers();
      invalidateShared();
      useStore.setState(saved);
    }
  });

  it.each(["code", "qa", "tracker", "memory"] as const)(
    "protects %s while reviewing a replacement sign-in",
    async (kind) => {
      const saved = useStore.getState();
      const viewer = { authenticated: true, subject: "ada", org: "dev", roles: ["USER"], ns_roles: { team: "viewer" } };
      let finish!: (w: WhoAmI) => void;
      const verify = vi.mocked(whoamiWhenReady).mockReturnValueOnce(
        new Promise((resolve) => {
          finish = resolve;
        }),
      );
      const initial = { ...row("team", "viewer"), kind };
      const mine = vi.mocked(listMine).mockRejectedValueOnce(new Error("offline"));
      invalidateShared();
      useStore.setState({
        identity: { org: "dev", namespace: "team", agent: "loom-ui" },
        whoami: viewer,
        myNamespaces: [initial],
        sessionExpired: false,
      });
      const read = () => {
        const s = useStore.getState();
        return {
          memory: isMemoryNamespace("team", s.myNamespaces),
          kind: kindOf("team", s.myNamespaces),
          audit: canSeeReads(s.whoami, s.myNamespaces),
        };
      };
      try {
        const check = tokenChangedElsewhere("same-person", null);
        const during = read();
        finish(viewer);
        await check;
        expect(useStore.getState().myNamespaces).toBeNull();
        expect(during).toMatchObject({ memory: kind === "memory", audit: false });
        if (kind !== "memory") expect(read().kind).toBe(kind);
        useStore
          .getState()
          .setMyNamespaces(
            Object.assign([{ ...row("team", "viewer"), token_role: "viewer" as const }], { token_roles_read: true }),
          );
        expect(read()).toEqual({ kind: "memory", memory: true, audit: false });
      } finally {
        useStore.getState().setMyNamespaces([]);
        invalidateShared();
        useStore.setState(saved);
        verify.mockReset();
        mine.mockReset();
      }
    },
  );

  it("drops a repository grant from the previous token while checking a replacement", async () => {
    const saved = useStore.getState();
    const previous = { authenticated: true, subject: "ada", org: "dev", roles: [], ns_roles: { "code-app": "admin" } };
    const next = { ...previous, ns_roles: { "code-app": "viewer" } };
    const mine = vi
      .mocked(listMine)
      .mockResolvedValueOnce([{ ...row("code-app", "admin"), token_role: "admin" }])
      .mockRejectedValue(new Error("down"));
    let finish!: (w: WhoAmI) => void;
    const verify = vi.mocked(whoamiWhenReady).mockReturnValueOnce(
      new Promise((resolve) => {
        finish = resolve;
      }),
    );
    invalidateShared();
    useStore.setState({
      identity: { org: "dev", namespace: "code-app", agent: "loom-ui" },
      whoami: previous,
      myNamespaces: null,
      sessionExpired: false,
    });
    const hook = renderHook(() => useRepositoryRoleRead("dev", "code-app"));
    let check: Promise<void> | undefined;
    try {
      await waitFor(() => expect(hook.result.current.role).toBe("admin"));
      act(() => {
        check = tokenChangedElsewhere("same-person", null);
      });
      expect(hook.result.current.rows).toBeNull();
      expect(hook.result.current.role).not.toBe("admin");
      await act(async () => {
        finish(next);
        await check;
      });
      expect(hook.result.current.role).not.toBe("admin");
    } finally {
      hook.unmount();
      finish?.(next);
      await check;
      mine.mockReset();
      verify.mockReset();
      invalidateShared();
      useStore.setState(saved);
    }
  });

  it.each([true, false])(
    "rechecks the linked namespace and the org picker after verifying an org admin (%s)",
    async (allowed) => {
      const saved = useStore.getState();
      const admin = { authenticated: true, subject: "ada", org: "dev", roles: ["ORG_ADMIN"], reads_org: true };
      const mine = vi.mocked(listMine).mockResolvedValueOnce([row("mine", "admin")]);
      const verify = vi.mocked(whoamiWhenReady).mockResolvedValueOnce(admin);
      const linked: MyNamespaceEntry = { ...row("linked", "jwt"), added: true };
      const before: MyNamespaceEntry = { ...row("old", "jwt"), added: true };
      useStore.setState({
        identity: { org: "dev", namespace: "linked", agent: "loom-ui" },
        whoami: admin,
        myNamespaces: [linked],
        reachedNamespaces: [linked],
        orgNamespaces: [before],
        sessionExpired: false,
      });
      try {
        if (!allowed) vi.mocked(getNamespace).mockResolvedValueOnce(null);
        const check = tokenChangedElsewhere("same-person", null);
        expect(useStore.getState()).toMatchObject({ reachedNamespaces: [], orgNamespaces: [], myNamespaces: null });
        await check;
        expect(getNamespace).toHaveBeenCalledWith({ org: "dev", namespace: "linked" });
        if (allowed) expect(useStore.getState().myNamespaces?.map((m) => m.namespace)).toEqual(["mine", "linked"]);
        else expect(useStore.getState()).toMatchObject({ deniedNamespace: "linked", identity: { namespace: "" } });
        expect(useStore.getState().orgNamespaces.map((m) => m.namespace)).toEqual(["fresh"]);
      } finally {
        mine.mockReset();
        verify.mockReset();
        invalidateShared();
        useStore.setState(saved);
      }
    },
  );

  // namespace.get and namespace.list refuse a token of another org: a platform admin who
  // administers its own org reads neither the page's namespace nor the org list of the org it
  // opened in this tab, and reads both in its own org.
  it.each([
    ["in an org it opened", "other", false],
    ["in its own org", null, true],
  ])(
    "reads the page's namespace and the org picker after verifying a platform admin who administers its own org only there (%s)",
    async (_where, opened, reaches) => {
      const saved = useStore.getState();
      const admin = {
        authenticated: true,
        subject: "ada",
        org: "home",
        roles: ["PLATFORM_ADMIN", "ORG_ADMIN"],
        reads_org: true,
        org_reach: true,
      };
      const org = opened ?? "home";
      const mine = vi.mocked(listMine).mockResolvedValueOnce([row("mine", "admin")]);
      const verify = vi.mocked(whoamiWhenReady).mockResolvedValueOnce(admin);
      const list = vi.mocked(listOrgNamespaces).mockClear();
      const get = vi.mocked(getNamespace).mockClear();
      if (opened) sessionStorage.setItem("loom_opened_org_v1", opened);
      useStore.setState({
        identity: { org, namespace: "mine", agent: "loom-ui" },
        whoami: admin,
        myNamespaces: [row("mine", "admin")],
        orgNamespaces: [],
        sessionExpired: false,
      });
      try {
        await tokenChangedElsewhere("same-person", null);
        expect(mine.mock.calls.at(-1)?.[0]).toBe(org);
        expect(get.mock.calls.map(([id]) => `${id.org}/${id.namespace}`)).toEqual(reaches ? ["home/mine"] : []);
        expect(list.mock.calls.map(([o]) => o)).toEqual(reaches ? ["home"] : []);
        expect(useStore.getState().orgNamespaces.map((m) => m.namespace)).toEqual(reaches ? ["fresh"] : []);
      } finally {
        sessionStorage.removeItem("loom_opened_org_v1");
        mine.mockReset();
        verify.mockReset();
        invalidateShared();
        useStore.setState(saved);
      }
    },
  );

  it("rejects the previous tracker's membership answer during sign-in", async () => {
    const saved = useStore.getState();
    const previous = { authenticated: true, subject: "ada", org: "dev", roles: ["USER"] };
    const viewer = { ...previous, roles: [], ns_roles: { team: "viewer" } };
    let finish!: (v: MyNamespaceEntry[]) => void;
    let confirm!: (w: WhoAmI) => void;
    const verify = vi.mocked(whoamiWhenReady).mockReturnValueOnce(
      new Promise((resolve) => {
        confirm = resolve;
      }),
    );
    const mine = vi
      .mocked(listMine)
      .mockReturnValueOnce(
        new Promise((resolve) => {
          finish = resolve;
        }),
      )
      .mockResolvedValueOnce([row("team", "viewer")]);
    useStore.setState({
      identity: { org: "dev", namespace: "team", agent: "loom-ui" },
      whoami: previous,
      myNamespaces: [row("team", "admin")],
      sessionExpired: false,
    });
    const hook = renderHook(() => useTrackerSources("dev"));
    let pending!: Promise<void>;
    let check!: Promise<void>;
    let during: MyNamespaceEntry[] | null = null;
    try {
      await act(async () => {
        pending = hook.result.current.refresh();
        check = tokenChangedElsewhere("same-person", null);
        finish([row("team", "admin")]);
        await pending;
        during = useStore.getState().myNamespaces;
        confirm(viewer);
        await check;
      });
      expect(during).toBeNull();
      expect(useStore.getState().myNamespaces?.[0].role).toBe("viewer");
    } finally {
      hook.unmount();
      mine.mockReset();
      verify.mockReset();
      invalidateShared();
      useStore.setState(saved);
    }
  });

  it.each(["pending", "unavailable", "retried"])(
    "blocks role checks while replacement claims are %s",
    async (state) => {
      vi.useFakeTimers();
      const previous = { authenticated: true, subject: "ada", org: "dev", roles: ["USER"] };
      const scoped = { ...previous, roles: [], ns_roles: { team: "viewer" } };
      const grant = row("team", "admin");
      const unread = Object.assign([{ ...grant, token_role: null }], { token_roles_read: false });
      const mine = vi.mocked(listMine).mockClear().mockResolvedValue(unread);
      let ready!: (w: WhoAmI) => void;
      const verify = vi.mocked(whoamiWhenReady);
      if (state !== "pending") verify.mockRejectedValueOnce(new Error("down")).mockResolvedValueOnce(scoped);
      else
        verify.mockReturnValueOnce(
          new Promise<WhoAmI>((resolve) => {
            ready = resolve;
          }),
        );
      useStore.setState({
        identity: { org: "dev", namespace: "team", agent: "loom-ui" },
        whoami: previous,
        myNamespaces: [grant],
        sessionExpired: false,
      });
      const change = tokenChangedElsewhere("same-person", null);
      try {
        if (state !== "pending") await change;
        const answer = await recoverMemberships("dev").catch(() => null);
        const { whoami, myNamespaces } = useStore.getState();
        expect(whoami).toMatchObject({ subject: "ada", org: "dev" });
        expect(whoami && heldRole(whoami, myNamespaces, "team")).toBeNull();
        expect(isNamespaceAdmin(whoami, myNamespaces, "team")).toBe(false);
        expect(answer).toBeNull();
        expect(myNamespaces).toBeNull();
        expect(mine).not.toHaveBeenCalled();
        if (state === "unavailable") {
          await vi.advanceTimersByTimeAsync(30_000);
        } else if (state === "retried") {
          await retrySignInCheck();
          expect(vi.getTimerCount()).toBe(0);
        } else {
          ready(scoped);
          await change;
        }
        expect(useStore.getState().whoami).toBe(scoped);
        expect(useStore.getState().myNamespaces).toBe(unread);
        expect(heldRole(scoped, unread, "team")).toBeNull();
      } finally {
        ready?.(scoped);
        await change;
        vi.useRealTimers();
        mine.mockReset();
        verify.mockReset();
        invalidateShared();
        useStore.setState({ whoami: null, myNamespaces: null });
      }
    },
  );

  it("drops reached rows and keeps only the refusal while the new token's list is unread", async () => {
    const saved = useStore.getState();
    invalidateShared();
    vi.mocked(listMine).mockRejectedValueOnce(new Error("offline"));
    try {
      const own = row("team", "admin");
      useStore.setState({
        whoami: { authenticated: true, subject: "ada", org: "dev", roles: ["ORG_ADMIN"], reads_org: true },
        myNamespaces: [own],
        reachedNamespaces: [],
        reachRefused: "nowhere",
      });
      useStore.getState().addReachedNamespace(row("group-b-shared", "jwt"));
      expect(useStore.getState().myNamespaces).toHaveLength(2);
      await tokenChangedElsewhere("same-person", null);
      const now = useStore.getState();
      expect(now).toMatchObject({ reachedNamespaces: [], reachRefused: null });
      expect(now.myNamespaces).toHaveLength(0);
      expect(now.myNamespaces).toHaveProperty("listUnread", true);
      expect(now.myNamespaces).toHaveProperty("denied", new Set(["nowhere"]));
      expect(now.whoami?.roles).toEqual(["ADMIN"]);
      expect(heldRole(now.whoami!, now.myNamespaces, "nowhere")).toBe("none");
    } finally {
      invalidateShared();
      useStore.setState(saved);
    }
  });
});
