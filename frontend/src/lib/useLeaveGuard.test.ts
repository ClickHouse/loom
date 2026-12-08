import { act, renderHook } from "../test/rtl";
import { afterEach, expect, it, vi } from "vitest";
import { useStore } from "./state";
import { useLeaveGuard } from "./useLeaveGuard";

vi.mock("../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api")>()),
  setSavedNamespace: vi.fn(),
}));
import { setSavedNamespace } from "../api";

afterEach(() => {
  vi.mocked(setSavedNamespace).mockClear();
  useStore.setState({ whoami: null, myNamespaces: null, identity: null });
});

// A switch away from a page with unsent work asks first; staying saves the namespace the
// tab is on again, in the browser only when only the platform admin role opens it.
it.each([
  ["a namespace its grant names", "joined", [["joined", false]]],
  ["a namespace only the role opens", "group-b", [["group-b", true]]],
])("staying on %s saves it again", async (_what, here, saved) => {
  useStore.setState({
    whoami: { authenticated: true, subject: "ada", org: "dev", namespaces: [], roles: ["PLATFORM_ADMIN"] },
    myNamespaces: [{ namespace: "joined", role: "writer", status: "active" } as never],
    identity: { org: "dev", namespace: here, agent: "loom-ui" },
  });
  renderHook(() => useLeaveGuard(true, async () => false));
  await act(async () => {
    useStore.getState().setIdentity({ org: "dev", namespace: "elsewhere", agent: "loom-ui" });
    await Promise.resolve();
  });
  expect(useStore.getState().identity?.namespace).toBe(here);
  expect(vi.mocked(setSavedNamespace).mock.calls).toEqual(saved);
});
