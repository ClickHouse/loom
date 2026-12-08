import { cleanup, render, screen, waitFor, within } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { invalidateShared, sharedMine } from "../lib/sharedReads";
import { useStore } from "../lib/state";
import { pendingKey } from "../lib/waitingRequests";
import { codeRepoFixture, stubCodeFetch } from "../test/codeRepos";
import { CodeView } from "./Code";

vi.mock("../components/ConfirmDialog", () => ({ confirmAction: vi.fn(async () => true) }));

// A bulk join, leave or withdraw changes the caller's memberships, which other components read
// through the shared list_mine read for 30 s: the apply drops it.

const BRANCHES = ["main", "dev"].map((branch) => ({
  ...codeRepoFixture,
  branch,
  namespace: `code-app-${branch}`,
  my_status: "none" as const,
  my_role: undefined,
}));

const listMineCalls = () =>
  vi.mocked(fetch).mock.calls.filter(([input]) => String(input).includes("/v1/namespace.list_mine")).length;

beforeEach(() => {
  invalidateShared();
  useStore.setState({ authed: true, identity: { org: "dev", namespace: "default", agent: "loom-ui" }, view: "code" });
  stubCodeFetch(() => BRANCHES, { "/v1/namespace.join": { joined: true, role: "viewer", status: "active" } });
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

it("Join all drops the shared list_mine read", async () => {
  await sharedMine("dev");
  const user = userEvent.setup();
  render(<CodeView />);
  await user.click(await screen.findByRole("button", { name: "More actions for acme/app" }, { timeout: 2000 }));
  await user.click(within(await screen.findByRole("menu")).getByRole("menuitem", { name: "Join all 2 branches" }));
  await waitFor(async () => {
    await sharedMine("dev");
    expect(listMineCalls()).toBe(2);
  });
});

it("Request access to all records each request that waits", async () => {
  localStorage.clear();
  useStore.setState({ whoami: { authenticated: true, subject: "alice", org: "dev" } });
  const restricted = BRANCHES.map((b) => ({ ...b, join_policy: "approval" as const }));
  stubCodeFetch(() => restricted, {
    "/v1/namespace.join": { joined: false, role: "viewer", status: "pending", requested_role: "viewer" },
  });
  const user = userEvent.setup();
  render(<CodeView />);
  await user.click(await screen.findByRole("button", { name: "More actions for acme/app" }, { timeout: 2000 }));
  const menu = within(await screen.findByRole("menu"));
  await user.click(menu.getByRole("menuitem", { name: "Request access to all 2 branches" }));
  // The next visit says how each was decided.
  await waitFor(() =>
    expect(JSON.parse(localStorage.getItem(pendingKey("alice", "dev")) || "null")).toEqual([
      "code-app-main::viewer",
      "code-app-dev::viewer",
    ]),
  );
  useStore.setState({ whoami: null });
});
