import { describe, expect, it, vi } from "vitest";
import { act, renderHook } from "../test/rtl";
import { useTrackerSources } from "../views/TrackerSources";
import { getNamespace, listMine, type MyNamespaceEntry, type WhoAmI } from "../api";
import { recoverMemberships } from "./recoverMemberships";
import { whoamiWhenReady } from "./session";
import { heldRole } from "./role";
import { invalidateShared } from "./sharedReads";
import { useStore } from "./state";
import { retrySignInCheck, tokenChangedElsewhere } from "./tokenElsewhere";

// Another tab signs the same person in again: their new whoami decides the page's roles,
// though the membership read after it fails.
vi.mock("../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api")>()),
  storedToken: () => "same-person",
  ownsToken: () => true,
  listTrackerSources: vi.fn(async () => ({ sources: [], self_service: false })),
  getNamespace: vi.fn(async () => ({ ...row("linked", "jwt"), active: true })),
  listOrgNamespaces: vi.fn(async () => ({ rows: [row("fresh", "jwt")], truncated: false })),
  listMine: vi.fn(async () => {
    throw new Error("list_mine is down");
  }),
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

  it("rechecks the linked namespace and the org picker after verifying an org admin", async () => {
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
      const check = tokenChangedElsewhere("same-person", null);
      expect(useStore.getState()).toMatchObject({ reachedNamespaces: [], orgNamespaces: [], myNamespaces: null });
      await check;
      expect(getNamespace).toHaveBeenCalledWith({ org: "dev", namespace: "linked" });
      expect(useStore.getState().myNamespaces?.map((m) => m.namespace)).toEqual(["mine", "linked"]);
      expect(useStore.getState().orgNamespaces.map((m) => m.namespace)).toEqual(["fresh"]);
    } finally {
      mine.mockReset();
      verify.mockReset();
      invalidateShared();
      useStore.setState(saved);
    }
  });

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

  it("drops what the org admin role reached or was refused once the same person's whoami lacks it", async () => {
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
    expect(useStore.getState()).toMatchObject({ reachedNamespaces: [], myNamespaces: null, reachRefused: null });
    expect(useStore.getState().whoami?.roles).toEqual(["ADMIN"]);
  });
});
