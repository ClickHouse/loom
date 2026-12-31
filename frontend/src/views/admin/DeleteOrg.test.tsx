import { cleanup, fireEvent, render, screen, waitFor, within } from "../../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { WhoAmI } from "../../api";
import type { OrgDeleted } from "../../api/orgs";
import { ApiError } from "../../lib/errors";
import { axeViolations } from "../../test/axe";
import { DeleteOrg } from "./DeleteOrg";

const api = vi.hoisted(() => ({ deleteOrg: vi.fn() }));
vi.mock("../../api/orgs", async (orig) => ({ ...(await orig<typeof import("../../api/orgs")>()), ...api }));

const orgAdmin: WhoAmI = { authenticated: true, subject: "ann@x.com", org: "acme", roles: ["org_admin"] };
const RECEIPT = "receipt-secret-0123456789";
const AFTER = "2026-02-01T00:00:00+00:00";
const answer = (over: Partial<OrgDeleted> = {}): OrgDeleted => ({
  name: "acme",
  state: "suspended",
  display_name: "Acme",
  legacy_name: false,
  origin: "admin",
  cell: "",
  version: 4,
  created_at: "2026-01-02T03:04:05Z",
  updated_at: "2026-01-02T03:04:05Z",
  owner_claim_version: 1,
  owner_claim_expires_at: null,
  claimed_at: "2026-01-03T03:04:05Z",
  delete_after: AFTER,
  receipt: RECEIPT,
  receipt_url: "/org/deletion",
  emailed: true,
  legal_holds: [],
  ...over,
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

const ask = async () => {
  await userEvent.click(screen.getByRole("button", { name: "Delete org…" }));
  return screen.findByRole("dialog", { name: "Delete acme" });
};

describe("DeleteOrg", () => {
  it("schedules the org's deletion once its name is typed, with no start at once, and shows the receipt once", async () => {
    api.deleteOrg.mockResolvedValue(answer());
    const { container } = render(<DeleteOrg org="acme" whoami={orgAdmin} />);
    expect(await axeViolations(container)).toEqual([]);
    const dialog = await ask();
    expect(within(dialog).queryByRole("checkbox")).toBeNull();
    const remove = within(dialog).getByRole("button", { name: "Delete org" });
    expect(remove).toBeDisabled();
    fireEvent.change(within(dialog).getByLabelText("Type acme to confirm"), { target: { value: "acme" } });
    fireEvent.change(within(dialog).getByLabelText(/Reason/), { target: { value: " moving off " } });
    fireEvent.click(remove);
    await waitFor(() => expect(api.deleteOrg).toHaveBeenCalledWith("acme", false, "moving off"));
    const shown = await screen.findByRole("dialog", { name: "Deletion receipt for acme" });
    expect(within(shown).getByText(RECEIPT)).toBeInTheDocument();
    expect(within(shown).getByText(/mailed to your sign-in address too/)).toBeInTheDocument();
    expect(within(shown).getByText(`${window.location.origin}/org/deletion`)).toBeInTheDocument();
    await userEvent.click(within(shown).getByRole("button", { name: "Done" }));
    expect(screen.queryByText(RECEIPT)).toBeNull();
    expect(screen.getByText(/acme is suspended, and its deletion starts/)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Delete org…" })).toBeNull();
  });

  it("shows no receipt dialog for an answer that carries no receipt", async () => {
    api.deleteOrg.mockResolvedValue(answer({ receipt: "" }));
    render(<DeleteOrg org="acme" whoami={orgAdmin} />);
    const dialog = await ask();
    fireEvent.change(within(dialog).getByLabelText("Type acme to confirm"), { target: { value: "acme" } });
    fireEvent.click(within(dialog).getByRole("button", { name: "Delete org" }));
    expect(await screen.findByText(/acme is suspended, and its deletion starts/)).toBeInTheDocument();
    expect(screen.queryByRole("dialog", { name: "Deletion receipt for acme" })).toBeNull();
  });

  it("keeps the dialog open with the server's refusal", async () => {
    api.deleteOrg.mockRejectedValue(
      new ApiError({ status: 403, code: "AUTH_INSUFFICIENT", message: "deleting org 'acme' needs a platform admin" }),
    );
    render(<DeleteOrg org="acme" whoami={orgAdmin} />);
    const dialog = await ask();
    fireEvent.change(within(dialog).getByLabelText("Type acme to confirm"), { target: { value: "acme" } });
    fireEvent.click(within(dialog).getByRole("button", { name: "Delete org" }));
    expect(await within(dialog).findByRole("alert")).toBeInTheDocument();
    expect(screen.getByRole("dialog", { name: "Delete acme" })).toBeInTheDocument();
  });

  it.each([
    ["a delegated org admin token", { ...orgAdmin, delegated: true }],
    ["a scoped org admin token", { ...orgAdmin, ns_roles: { team: "admin" } }],
    ["an auth-off server's user", { authenticated: false }],
  ])("offers %s no deletion", (_, whoami: WhoAmI) => {
    render(<DeleteOrg org="acme" whoami={whoami} />);
    expect(
      screen.getByText("Only an org admin of acme, signed in on their own token, deletes it here."),
    ).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Delete org…" })).toBeNull();
  });
});
