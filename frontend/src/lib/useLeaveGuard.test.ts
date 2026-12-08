import { act, renderHook } from "../test/rtl";
import { afterEach, expect, it, vi } from "vitest";
import { useStore } from "./state";
import { useLeaveGuard } from "./useLeaveGuard";

vi.mock("../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api")>()),
  // Saves in this browser, as the real one does, so `savePick` sees its pick.
  setSavedNamespace: vi.fn((ns: string) => localStorage.setItem("loom_namespace_v1", ns)),
  forgetSavedNamespace: vi.fn(),
  listMine: vi.fn(async () => [{ namespace: "joined", role: "writer", status: "active" }]),
}));
import { forgetSavedNamespace, setSavedNamespace } from "../api";

afterEach(() => {
  vi.mocked(setSavedNamespace).mockClear();
  vi.mocked(forgetSavedNamespace).mockClear();
  localStorage.clear();
  useStore.setState({ whoami: null, identity: null, linkOpened: null });
});

// A switch away from a page with unsent work asks first. Staying saves the namespace the tab
// is on again (`savePick`: server-side for a platform admin only where list_mine names a
// grant), unless a link opened it: then the pick saved before the switch comes back.
it.each([
  ["a namespace its grant names", "joined", null, null, [["joined", true], ["joined"]], false],
  ["a namespace only the role opens", "group-b", null, null, [["group-b", true]], false],
  ["a link's namespace, with an earlier pick", "group-b", "group-b", "joined", [["joined", true], ["joined"]], false],
  ["a link's namespace, with no earlier pick", "group-b", "group-b", null, [], true],
])("staying on %s", async (_what, here, linkOpened, savedBefore, saved, forgot) => {
  if (savedBefore) localStorage.setItem("loom_namespace_v1", savedBefore);
  useStore.setState({
    whoami: { authenticated: true, subject: "ada", org: "dev", namespaces: [], roles: ["PLATFORM_ADMIN"] },
    identity: { org: "dev", namespace: here, agent: "loom-ui" },
    linkOpened,
  });
  renderHook(() => useLeaveGuard(true, async () => false));
  await act(async () => {
    useStore.getState().setIdentity({ org: "dev", namespace: "elsewhere", agent: "loom-ui" });
    await new Promise((r) => setTimeout(r, 0));
  });
  expect(useStore.getState().identity?.namespace).toBe(here);
  expect(vi.mocked(setSavedNamespace).mock.calls).toEqual(saved);
  expect(vi.mocked(forgetSavedNamespace).mock.calls.length > 0).toBe(forgot);
});
