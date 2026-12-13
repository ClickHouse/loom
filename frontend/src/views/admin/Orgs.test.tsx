import { cleanup, fireEvent, render, screen, waitFor, within } from "../../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { Org, OrgClaimed } from "../../api/orgs";
import { useStore } from "../../lib/state";

const api = vi.hoisted(() => ({
  listOrgs: vi.fn(),
  getOrg: vi.fn(),
  createOrg: vi.fn(),
  updateOrg: vi.fn(),
  deleteOrg: vi.fn(),
}));
vi.mock("../../api/orgs", async (orig) => ({ ...(await orig<typeof import("../../api/orgs")>()), ...api }));
// The confirm dialog renders in the app shell, not here: every confirmation says yes.
vi.mock("../../components/ConfirmDialog", () => ({ confirmAction: vi.fn().mockResolvedValue(true) }));
vi.mock("../../components/Toast", async (orig) => ({
  ...(await orig<typeof import("../../components/Toast")>()),
  toast: vi.fn(),
  toastError: vi.fn(),
  toastErrorLine: vi.fn(),
}));

import { confirmAction } from "../../components/ConfirmDialog";
import { toastErrorLine } from "../../components/Toast";
import { ApiError } from "../../lib/errors";
import { axeViolations } from "../../test/axe";
import { Orgs } from "./Orgs";

const org = (over: Partial<Org>): Org => ({
  name: "acme",
  state: "active",
  display_name: "Acme",
  legacy_name: false,
  origin: "admin",
  cell: "",
  version: 3,
  created_at: "2026-01-02T03:04:05Z",
  updated_at: "2026-01-02T03:04:05Z",
  owner_claim_version: 1,
  owner_claim_expires_at: null,
  claimed_at: "2026-01-03T03:04:05Z",
  ...over,
});

const ROWS = [
  org({}),
  org({ name: "beta", state: "suspended", origin: "self_service", claimed_at: null }),
  org({ name: "gamma", state: "deleting", origin: "config", owner_claim_version: 0, claimed_at: null }),
  org({ name: "delta", state: "deleted", display_name: "", origin: "backfill" }),
];
const CLAIM = "claim-secret-0123456789";
const claimed = (row: Org): OrgClaimed => ({
  ...row,
  owner_claim: CLAIM,
  claim_url: "https://loom.example.com/org/claim",
});

const menuOf = async (name: string) => {
  await userEvent.click(await screen.findByRole("button", { name: `Actions for ${name}` }));
  return (await screen.findAllByRole("menuitem")).map((i) => i.textContent);
};

beforeEach(() => {
  api.listOrgs.mockResolvedValue({ orgs: ROWS, next_cursor: "" });
  useStore.setState({ whoami: { authenticated: true, org: "root", roles: ["platform_admin"] } as never });
  localStorage.clear();
  sessionStorage.clear();
});
afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe("Orgs", () => {
  it.each([
    ["an org admin", { authenticated: true, roles: ["org_admin"] }],
    ["anyone on a server with auth off", { authenticated: false }],
  ])("is closed to %s, and reads nothing", (_, whoami) => {
    useStore.setState({ whoami: whoami as never });
    render(<Orgs />);
    expect(screen.getByText("Platform admins only")).toBeInTheDocument();
    expect(api.listOrgs).not.toHaveBeenCalled();
  });

  it("lists every state, leaves out the cell column with no router, and passes axe", async () => {
    const { container } = render(<Orgs />);
    const table = await screen.findByRole("table", { name: "Orgs" });
    for (const state of ["active", "suspended", "deleting", "deleted"]) {
      expect(within(table).getByText(state)).toBeInTheDocument();
    }
    expect(within(table).queryByRole("columnheader", { name: "Cell" })).toBeNull();
    expect(within(table).getByRole("columnheader", { name: "Owner claim" })).toBeInTheDocument();
    expect(within(table).getByText("Expired unclaimed", { exact: false })).toBeTruthy();
    expect(api.listOrgs).toHaveBeenCalledWith({}, "", expect.anything());
    expect(await axeViolations(container)).toEqual([]);
  });

  it("shows the cell column once a row has a cell", async () => {
    api.listOrgs.mockResolvedValue({ orgs: [org({ cell: "eu-1" }), org({ name: "beta" })], next_cursor: "" });
    render(<Orgs />);
    const table = await screen.findByRole("table", { name: "Orgs" });
    expect(within(table).getByRole("columnheader", { name: "Cell" })).toBeInTheDocument();
    expect(within(table).getByText("eu-1")).toBeInTheDocument();
  });

  it("says how an org gets here when the directory is empty", async () => {
    api.listOrgs.mockResolvedValue({ orgs: [], next_cursor: "" });
    render(<Orgs />);
    expect(await screen.findByText("No orgs yet")).toBeInTheDocument();
    expect(screen.getByText(/signs up for one/)).toBeInTheDocument();
  });

  it("filters by state and origin, and pages with the cursor", async () => {
    api.listOrgs.mockResolvedValueOnce({ orgs: ROWS.slice(0, 2), next_cursor: "beta" });
    render(<Orgs />);
    api.listOrgs.mockResolvedValueOnce({ orgs: ROWS.slice(2), next_cursor: "" });
    await userEvent.click(await screen.findByRole("button", { name: "Load more" }));
    await screen.findByText("gamma");
    expect(api.listOrgs).toHaveBeenLastCalledWith({}, "beta");
    expect(screen.queryByRole("button", { name: "Load more" })).toBeNull();

    // Click UI's Select items carry no option role; they are addressed by value.
    const pick = async (select: string, value: string) => {
      await userEvent.click(screen.getByRole("button", { name: select }));
      await userEvent.click(document.querySelector<HTMLElement>(`[cui-select-item][data-value="${value}"]`)!);
    };
    await pick("Filter orgs by state", "suspended");
    await waitFor(() => expect(api.listOrgs).toHaveBeenLastCalledWith({ state: "suspended" }, "", expect.anything()));
    await pick("Filter orgs by origin", "self_service");
    await waitFor(() =>
      expect(api.listOrgs).toHaveBeenLastCalledWith(
        { state: "suspended", origin: "self_service" },
        "",
        expect.anything(),
      ),
    );
  });

  it("suspends and reactivates at the row's version", async () => {
    api.updateOrg.mockImplementation(async (row: Org, change: { state: string }) => ({
      ...claimed(row),
      ...change,
      version: row.version + 1,
      owner_claim: "",
    }));
    render(<Orgs />);
    expect(await menuOf("acme")).toEqual(["Edit display name", "Issue owner claim", "Suspend"]);
    await userEvent.click(screen.getByRole("menuitem", { name: "Suspend" }));
    await waitFor(() => expect(api.updateOrg).toHaveBeenCalledWith(ROWS[0], { state: "suspended" }));
    expect(vi.mocked(confirmAction).mock.calls[0]?.[0].message).toMatch(/Nothing is deleted/);
    expect(await menuOf("beta")).toEqual(["Edit display name", "Issue owner claim", "Reactivate", "Delete"]);
    await userEvent.click(screen.getByRole("menuitem", { name: "Reactivate" }));
    await waitFor(() => expect(api.updateOrg).toHaveBeenLastCalledWith(ROWS[1], { state: "active" }));
  });

  it("does not offer the suspension of the org the token acts in", async () => {
    useStore.setState({ whoami: { authenticated: true, org: "acme", roles: ["platform_admin"] } as never });
    render(<Orgs />);
    await menuOf("acme");
    await userEvent.click(screen.getByRole("menuitem", { name: "Suspend" }));
    expect(screen.getByText(/Your token acts in this org/)).toBeInTheDocument();
    expect(api.updateOrg).not.toHaveBeenCalled();
  });

  it("reads a row again when it changed since it was read", async () => {
    const stale = new ApiError({
      status: 409,
      code: "PRECONDITION_FAILED",
      message: "org 'acme' is at version 4, not 3: read it again",
      detail: { reason: "version" },
    });
    api.updateOrg.mockRejectedValue(stale);
    api.getOrg.mockResolvedValue(org({ version: 4, display_name: "Acme Corp" }));
    render(<Orgs />);
    await menuOf("acme");
    await userEvent.click(screen.getByRole("menuitem", { name: "Suspend" }));
    await waitFor(() => expect(api.getOrg).toHaveBeenCalledWith("acme"));
    expect(await screen.findByText("Acme Corp")).toBeInTheDocument();
    expect(toastErrorLine).toHaveBeenCalledWith(expect.stringContaining("acme changed since it was read"), stale);
  });

  it("deletes only a suspended org, once its name is typed", async () => {
    api.deleteOrg.mockResolvedValue(org({ name: "beta", state: "deleting" }));
    render(<Orgs />);
    expect(await menuOf("acme")).not.toContain("Delete");
    await userEvent.keyboard("{Escape}");
    for (const name of ["gamma", "delta"]) {
      expect(screen.queryByRole("button", { name: `Actions for ${name}` })).toBeNull();
    }
    await menuOf("beta");
    await userEvent.click(screen.getByRole("menuitem", { name: "Delete" }));
    const dialog = await screen.findByRole("dialog", { name: "Delete beta" });
    expect(within(dialog).getByText(/cannot be undone/)).toBeInTheDocument();
    const remove = within(dialog).getByRole("button", { name: "Delete org" });
    fireEvent.change(within(dialog).getByLabelText("Type beta to confirm"), { target: { value: "bet" } });
    expect(remove).toBeDisabled();
    fireEvent.change(within(dialog).getByLabelText("Type beta to confirm"), { target: { value: "beta" } });
    fireEvent.click(remove);
    await waitFor(() => expect(api.deleteOrg).toHaveBeenCalledWith("beta", false, ""));
    await waitFor(() => expect(screen.getAllByText("deleting")).toHaveLength(2));
  });

  it("reads an org it deleted again until it is deleted", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      api.deleteOrg.mockResolvedValue(org({ name: "beta", state: "deleting" }));
      api.getOrg.mockResolvedValue(org({ name: "beta", state: "deleted" }));
      render(<Orgs />);
      await menuOf("beta");
      await userEvent.click(screen.getByRole("menuitem", { name: "Delete" }));
      const dialog = await screen.findByRole("dialog", { name: "Delete beta" });
      fireEvent.change(within(dialog).getByLabelText("Type beta to confirm"), { target: { value: "beta" } });
      fireEvent.click(within(dialog).getByRole("button", { name: "Delete org" }));
      await waitFor(() => expect(screen.getAllByText("deleting")).toHaveLength(2));
      expect(api.getOrg).not.toHaveBeenCalled();
      await vi.advanceTimersByTimeAsync(15_000);
      await waitFor(() => expect(screen.getAllByText("deleted")).toHaveLength(2));
      expect(api.getOrg).toHaveBeenCalledWith("beta");
      // Deleted: not read again.
      await vi.advanceTimersByTimeAsync(30_000);
      expect(api.getOrg).toHaveBeenCalledTimes(1);
    } finally {
      vi.useRealTimers();
    }
  });

  it("explains the grace, and deletes now with a reason", async () => {
    const grace = new ApiError({
      status: 409,
      code: "ORG_DELETE_GRACE",
      message: "org 'beta' was suspended less than its grace ago",
      detail: { deletable_at: "2026-02-01T00:00:00+00:00" },
    });
    api.deleteOrg.mockRejectedValueOnce(grace).mockResolvedValueOnce(org({ name: "beta", state: "deleting" }));
    render(<Orgs />);
    await menuOf("beta");
    await userEvent.click(screen.getByRole("menuitem", { name: "Delete" }));
    const dialog = await screen.findByRole("dialog", { name: "Delete beta" });
    fireEvent.change(within(dialog).getByLabelText("Type beta to confirm"), { target: { value: "beta" } });
    fireEvent.click(within(dialog).getByRole("button", { name: "Delete org" }));
    expect(await within(dialog).findByText(/Delete it after Feb 1, 2026/)).toBeInTheDocument();
    await userEvent.click(within(dialog).getByRole("checkbox", { name: /Delete now/ }));
    expect(within(dialog).getByRole("button", { name: "Delete org" })).toBeDisabled();
    fireEvent.change(within(dialog).getByLabelText(/Reason/), { target: { value: "requested by the owner" } });
    fireEvent.click(within(dialog).getByRole("button", { name: "Delete org" }));
    await waitFor(() => expect(api.deleteOrg).toHaveBeenLastCalledWith("beta", true, "requested by the owner"));
  });

  it("checks the name rule before it creates, then shows the owner claim once and stores it nowhere", async () => {
    api.createOrg.mockImplementation(async (name: string) => claimed(org({ name, version: 1, claimed_at: null })));
    render(<Orgs />);
    await userEvent.click(await screen.findByRole("button", { name: "Create org" }));
    const dialog = await screen.findByRole("dialog", { name: "Create org" });
    const name = within(dialog).getByLabelText(/^Name/);
    for (const bad of ["Acme", "-acme", "xn--acme", "a_b"]) {
      fireEvent.change(name, { target: { value: bad } });
      expect(within(dialog).getByRole("button", { name: "Create" })).toBeDisabled();
    }
    expect(api.createOrg).not.toHaveBeenCalled();
    fireEvent.change(name, { target: { value: "new-org" } });
    fireEvent.click(within(dialog).getByRole("button", { name: "Create" }));
    await waitFor(() => expect(api.createOrg).toHaveBeenCalledWith("new-org", ""));

    const shown = await screen.findByRole("dialog", { name: "Owner claim for new-org" });
    expect(within(shown).getByText(CLAIM)).toBeInTheDocument();
    expect(within(shown).getByRole("button", { name: "Copy the owner claim" })).toBeInTheDocument();
    const stored = [localStorage, sessionStorage].flatMap((s) => Object.keys(s).map((k) => s.getItem(k) ?? ""));
    expect(stored.join("\n")).not.toContain(CLAIM);
    await userEvent.click(within(shown).getByRole("button", { name: "Done" }));
    await waitFor(() => expect(screen.queryByText(CLAIM)).toBeNull());
  });

  it("reissues an owner claim at the row's version and keeps it out of the row", async () => {
    api.updateOrg.mockImplementation(async (row: Org) => claimed({ ...row, version: row.version + 1 }));
    render(<Orgs />);
    await menuOf("acme");
    await userEvent.click(screen.getByRole("menuitem", { name: "Issue owner claim" }));
    await waitFor(() => expect(api.updateOrg).toHaveBeenCalledWith(ROWS[0], { reissue_owner_claim: true }));
    const shown = await screen.findByRole("dialog", { name: "Owner claim for acme" });
    expect(within(shown).getByText(CLAIM)).toBeInTheDocument();
    await userEvent.click(within(shown).getByRole("button", { name: "Done" }));
    await waitFor(() => expect(screen.queryByText(CLAIM)).toBeNull());
    // The next change names the row's new version, which the answer carried.
    api.updateOrg.mockClear();
    await menuOf("acme");
    await userEvent.click(screen.getByRole("menuitem", { name: "Suspend" }));
    await waitFor(() =>
      expect(api.updateOrg).toHaveBeenCalledWith(expect.objectContaining({ version: 4 }), { state: "suspended" }),
    );
    expect(api.updateOrg.mock.calls[0]?.[0]).not.toHaveProperty("owner_claim");
  });

  it("renames at the row's version, and after a stale version saves at the version read again", async () => {
    const stale = new ApiError({ status: 409, code: "PRECONDITION_FAILED", detail: { reason: "version" } });
    api.updateOrg.mockRejectedValueOnce(stale).mockImplementation(async (row: Org, change: object) => ({
      ...claimed(row),
      ...change,
      owner_claim: "",
    }));
    api.getOrg.mockResolvedValue(org({ version: 5, display_name: "Acme Inc" }));
    render(<Orgs />);
    await menuOf("acme");
    await userEvent.click(screen.getByRole("menuitem", { name: "Edit display name" }));
    const dialog = await screen.findByRole("dialog", { name: "Edit acme" });
    fireEvent.change(within(dialog).getByLabelText("Display name"), { target: { value: "Acme Corp" } });
    fireEvent.click(within(dialog).getByRole("button", { name: "Save" }));
    expect(await within(dialog).findByText(/changed since it was read/)).toBeInTheDocument();
    fireEvent.click(within(dialog).getByRole("button", { name: "Save" }));
    await waitFor(() =>
      expect(api.updateOrg).toHaveBeenLastCalledWith(expect.objectContaining({ version: 5 }), {
        display_name: "Acme Corp",
      }),
    );
  });
});
