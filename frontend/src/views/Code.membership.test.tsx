import { cleanup, render, screen, waitFor, within } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { invalidateShared, sharedMine } from "../lib/sharedReads";
import { useStore } from "../lib/state";
import { codeRepoFixture, stubCodeFetch } from "../test/codeRepos";
import { CodeView } from "./Code";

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
