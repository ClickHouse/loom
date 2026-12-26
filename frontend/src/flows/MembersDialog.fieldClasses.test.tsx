/** A member's field classes: listed on their row, and changed from a menu by an admin of the
 *  namespace, which writes the grant again at its role with the new classes. An admin's row
 *  offers none: an admin reads every class. A row that folds a person's spellings lists the
 *  classes of each one's grant, so the dialog says which still hold once its one read of the
 *  grants after the write shows them. */
import { beforeEach, describe, expect, it, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import { render, screen, waitFor, within } from "../test/rtl";
import { MembersDialog } from "./MembersDialog";
import { useStore } from "../lib/state";
import { toast } from "../components/Toast";
import * as api from "../api";

vi.mock("../api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../api")>();
  return { ...actual, listGrants: vi.fn(), createGrant: vi.fn(async () => ({})) };
});
vi.mock("../components/Toast", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../components/Toast")>()),
  toast: vi.fn(),
}));

const at = "2026-09-17T14:50:28Z";
const ROWS = [
  {
    subject: "carol",
    role: "writer",
    status: "active",
    granted_at: at,
    granted_by: "alice",
    field_classes: ["contact"],
  },
  { subject: "dave", role: "admin", status: "active", granted_at: at, granted_by: "alice" },
];
const DEFINED = ["contact", "customer_id", "security_posture"];

beforeEach(() => {
  vi.clearAllMocks();
  useStore.setState({
    whoami: { authenticated: true, subject: "alice", org: "dev", roles: ["ADMIN"], namespaces: ["*"], reads_org: true },
  });
  vi.mocked(api.listGrants).mockResolvedValue({ rows: ROWS, defined_field_classes: DEFINED } as never);
});

describe("MembersDialog field classes", () => {
  it("lists a member's classes and adds one from the menu at the member's role", async () => {
    render(<MembersDialog open onOpenChange={() => {}} org="dev" namespace="team" />);
    expect(await screen.findByText(/reads contact unmasked/)).toBeVisible();
    expect(screen.queryByRole("button", { name: "Field classes dave reads unmasked" })).toBeNull();
    await userEvent.click(screen.getByRole("button", { name: "Field classes carol reads unmasked" }));
    const menu = await screen.findByRole("menu", { name: "Field classes carol reads unmasked" });
    expect(within(menu).getByRole("menuitemcheckbox", { name: "contact" })).toHaveAttribute("aria-checked", "true");
    await userEvent.click(within(menu).getByRole("menuitemcheckbox", { name: "customer_id" }));
    await waitFor(() =>
      expect(api.createGrant).toHaveBeenCalledWith({ org: "dev", namespace: "team" }, "carol", "writer", {
        fieldClasses: ["contact", "customer_id"],
      }),
    );
  });

  it("lists a held class the deployment no longer defines, so it can be cleared", async () => {
    vi.mocked(api.listGrants).mockResolvedValue({
      rows: [{ ...ROWS[0], field_classes: ["contact", "payroll"] }],
      defined_field_classes: DEFINED,
    } as never);
    render(<MembersDialog open onOpenChange={() => {}} org="dev" namespace="team" />);
    await userEvent.click(await screen.findByRole("button", { name: "Field classes carol reads unmasked" }));
    const menu = await screen.findByRole("menu", { name: "Field classes carol reads unmasked" });
    await userEvent.click(within(menu).getByRole("menuitemcheckbox", { name: "payroll" }));
    await waitFor(() =>
      expect(api.createGrant).toHaveBeenCalledWith({ org: "dev", namespace: "team" }, "carol", "writer", {
        fieldClasses: ["contact"],
      }),
    );
  });

  it("says a class another spelling's grant lists still holds after it is cleared", async () => {
    // carol's row folds the grant to her email, written before she verified it, which
    // lists customer_id; the write under carol clears it there only.
    const carol = { ...ROWS[0], also: ["carol@example.com"], field_classes: ["contact", "customer_id"] };
    vi.mocked(api.listGrants).mockResolvedValue({ rows: [carol], defined_field_classes: DEFINED } as never);
    render(<MembersDialog open onOpenChange={() => {}} org="dev" namespace="team" />);
    await userEvent.click(await screen.findByRole("button", { name: "Field classes carol reads unmasked" }));
    const menu = await screen.findByRole("menu", { name: "Field classes carol reads unmasked" });
    await userEvent.click(within(menu).getByRole("menuitemcheckbox", { name: "customer_id" }));
    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith(
        "carol still reads customer_id unmasked: their grant as carol@example.com lists it. " +
          "Remove carol and add them again to clear it.",
        "info",
        { stays: true },
      ),
    );
    expect(api.createGrant).toHaveBeenCalledWith({ org: "dev", namespace: "team" }, "carol", "writer", {
      fieldClasses: ["contact"],
    });
    // The first read and the one after the write: the classes are read from the latter.
    expect(api.listGrants).toHaveBeenCalledTimes(2);
  });

  it("says the classes a folded row reads once the read back shows them cleared", async () => {
    const carol = { ...ROWS[0], also: ["carol@example.com"], field_classes: ["contact", "customer_id"] };
    vi.mocked(api.listGrants)
      .mockResolvedValueOnce({ rows: [carol], defined_field_classes: DEFINED } as never)
      .mockResolvedValue({ rows: [{ ...carol, field_classes: ["contact"] }], defined_field_classes: DEFINED } as never);
    render(<MembersDialog open onOpenChange={() => {}} org="dev" namespace="team" />);
    await userEvent.click(await screen.findByRole("button", { name: "Field classes carol reads unmasked" }));
    const menu = await screen.findByRole("menu", { name: "Field classes carol reads unmasked" });
    await userEvent.click(within(menu).getByRole("menuitemcheckbox", { name: "customer_id" }));
    await waitFor(() => expect(toast).toHaveBeenCalledWith("carol reads contact unmasked", "ok"));
  });

  it("says another spelling's grant may list more when the read after the write fails", async () => {
    const carol = { ...ROWS[0], also: ["carol@example.com"], field_classes: ["contact", "customer_id"] };
    vi.mocked(api.listGrants)
      .mockResolvedValueOnce({ rows: [carol], defined_field_classes: DEFINED } as never)
      .mockRejectedValue(new Error("unavailable"));
    render(<MembersDialog open onOpenChange={() => {}} org="dev" namespace="team" />);
    await userEvent.click(await screen.findByRole("button", { name: "Field classes carol reads unmasked" }));
    const menu = await screen.findByRole("menu", { name: "Field classes carol reads unmasked" });
    await userEvent.click(within(menu).getByRole("menuitemcheckbox", { name: "customer_id" }));
    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith(
        "carol's grant lists contact; their grant as carol@example.com may list more",
        "info",
      ),
    );
  });
});
