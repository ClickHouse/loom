import { cleanup, render, screen, waitFor, within } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { BrowseEntry, MyNamespaceEntry } from "../api";
import { useStore } from "../lib/state";
import { invalidateShared, sharedMine } from "../lib/sharedReads";
import { Browse } from "./Browse";

// The page reads the caller's memberships through the shared list_mine read, which other
// components hold for 30 s: a join, a withdraw or a leave drops it, so the row shows the new
// standing and the next reader asks the server again.

const browse: BrowseEntry[] = [
  { namespace: "alpha", description: "", kind: "memory", owner_email: "", member_count: 1, created_at: "" },
];
const entry = (status: "active" | "pending"): MyNamespaceEntry => ({
  namespace: "alpha",
  role: "viewer",
  status,
  visibility: "public",
  description: "",
  joined_at: null,
  is_new: false,
  kind: "memory",
});
const listMine = vi.fn<() => Promise<MyNamespaceEntry[]>>();
const cancelNamespaceRequest = vi.fn(async () => ({}));
const leaveNamespace = vi.fn(async () => ({}));
const joinNamespace = vi.fn(async () => ({ joined: true, role: "viewer", status: "active" }));
vi.mock("../api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../api")>();
  return {
    ...actual,
    browseNamespaces: vi.fn(async () => browse),
    listMine: () => listMine(),
    cancelNamespaceRequest: () => cancelNamespaceRequest(),
    leaveNamespace: () => leaveNamespace(),
    joinNamespace: () => joinNamespace(),
  };
});
vi.mock("../components/ConfirmDialog", () => ({ confirmAction: vi.fn(async () => true) }));
vi.mock("../components/Toast", () => ({ toast: vi.fn(), toastError: vi.fn() }));

const row = () => screen.getByRole("button", { name: "alpha" }).closest<HTMLElement>(".list-row") as HTMLElement;

beforeEach(() => {
  invalidateShared();
  listMine.mockReset();
  joinNamespace.mockClear();
  useStore.setState({
    authed: true,
    whoami: { authenticated: true, subject: "alice", org: "acme" },
    identity: { org: "acme", namespace: "team", agent: "loom-ui" },
    view: "browse",
  });
});
afterEach(() => {
  cleanup();
  useStore.setState({ identity: null });
});

describe("Namespaces in your org: a membership change reads list_mine again", () => {
  it("a withdrawn request leaves the row", async () => {
    listMine.mockResolvedValueOnce([entry("pending")]).mockResolvedValue([]);
    const user = userEvent.setup();
    render(<Browse />);
    await user.click(await screen.findByRole("button", { name: "Withdraw request" }));
    await waitFor(() => expect(within(row()).getByRole("button", { name: "Join" })).toBeInTheDocument());
    expect(listMine).toHaveBeenCalledTimes(2);
  });

  it("a left namespace offers Join again", async () => {
    listMine.mockResolvedValueOnce([entry("active")]).mockResolvedValue([]);
    const user = userEvent.setup();
    render(<Browse />);
    await user.click(await screen.findByRole("button", { name: "Actions for alpha" }));
    await user.click(within(await screen.findByRole("menu")).getByRole("menuitem", { name: "Leave" }));
    await waitFor(() => expect(within(row()).getByRole("button", { name: "Join" })).toBeInTheDocument());
    expect(listMine).toHaveBeenCalledTimes(2);
  });

  it.each([
    [
      "a row's Join",
      async (user: ReturnType<typeof userEvent.setup>) => {
        await user.click(await screen.findByRole("button", { name: "Join" }));
        await user.click(await screen.findByRole("radio", { name: "Viewer" }));
        await user.click(screen.getByRole("button", { name: "Join as viewer" }));
      },
    ],
    [
      "a request for a typed name",
      async (user: ReturnType<typeof userEvent.setup>) => {
        await screen.findByRole("button", { name: "Join" });
        await user.type(screen.getByLabelText("Search namespaces"), "secret-ops");
        await user.click(await screen.findByRole("button", { name: "Request access" }));
      },
    ],
  ])("%s reads list_mine again", async (_, join) => {
    listMine.mockResolvedValue([]);
    const user = userEvent.setup();
    render(<Browse />);
    await join(user);
    await waitFor(() => expect(joinNamespace).toHaveBeenCalled());
    await waitFor(async () => {
      await sharedMine("acme");
      expect(listMine).toHaveBeenCalledTimes(2);
    });
  });
});
