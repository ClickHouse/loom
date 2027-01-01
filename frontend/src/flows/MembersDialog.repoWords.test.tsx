/** On a repository the members dialog names a viewer a reader and an admin a maintainer in
 *  every line: a member's role and its icon, a request, a role change and a withdrawal. */
import { beforeEach, describe, expect, it, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import { render, screen, waitFor, within } from "../test/rtl";
import { MembersDialog } from "./MembersDialog";
import { useStore } from "../lib/state";
import * as api from "../api";

const confirm = vi.hoisted(() => vi.fn(async (_opts: { title: string; message?: string }) => true));
vi.mock("../components/ConfirmDialog", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../components/ConfirmDialog")>()),
  confirmAction: confirm,
}));

const toast = vi.hoisted(() => vi.fn());
vi.mock("../components/Toast", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../components/Toast")>()),
  toast,
}));

vi.mock("../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api")>()),
  listGrants: vi.fn(),
  createGrant: vi.fn(async () => ({})),
  approveGrant: vi.fn(async () => ({})),
  cancelNamespaceRequest: vi.fn(async () => ({})),
  listMine: vi.fn(async () => []),
  isAuthDisabled: vi.fn(() => false),
}));

const at = "2026-09-17T14:50:28Z";
const row = (subject: string, role: string, extra: object = {}) => ({
  subject,
  role,
  status: "active",
  granted_at: at,
  granted_by: "ann",
  ...extra,
});

// An admin claim here is a `*` claim, which the server admits past what the token names
// (`reads_org`).
const signIn = (subject: string, roles: string[]) => {
  const star = roles.includes("ADMIN");
  useStore.setState({
    whoami: { authenticated: true, subject, org: "dev", roles, namespaces: star ? ["*"] : undefined, reads_org: star },
  });
};

const dialog = () => <MembersDialog open onOpenChange={() => {}} org="dev" namespace="code-api" kind="code" />;

beforeEach(() => {
  vi.clearAllMocks();
});

describe("MembersDialog on a repository", () => {
  it("words a member's role, its icon, a request and a role change as reader and maintainer", async () => {
    signIn("ann", ["ADMIN"]);
    vi.mocked(api.listGrants).mockResolvedValue({
      // A request for more rewrites dan's row as his own, from the time he asked.
      rows: [
        row("bob", "viewer"),
        row("dan", "viewer", { pending_role: "admin", granted_by: "dan", pending_since: at }),
      ],
    } as never);
    const user = userEvent.setup();
    render(dialog());
    const bob = (await screen.findByText("bob")).closest("li") as HTMLElement;
    expect(within(bob).getByLabelText("Reader", { selector: "[aria-label='Reader']" })).toBeInTheDocument();
    expect(screen.getByRole("dialog")).toHaveTextContent(/currently reader · requesting maintainer ·/);
    // dan's request card comes first; dan is listed as a member too, a reader meanwhile.
    const [asking, member] = screen.getAllByText("dan").map((e) => e.closest("li") as HTMLElement);
    expect(within(asking).getByLabelText("Maintainer")).toBeInTheDocument();
    expect(within(member).getByLabelText("Reader", { selector: "[aria-label='Reader']" })).toBeInTheDocument();
    expect(member).toHaveTextContent(/Asked for maintainer/);
    expect(member).not.toHaveTextContent(/Granted/);
    expect(screen.getByRole("dialog")).toHaveTextContent("Readers (2)");
    await user.click(screen.getByLabelText("Role for bob"));
    // Click UI's Select items carry no option role; the item is its label.
    await user.click(await screen.findByText("Maintainer"));
    await waitFor(() => expect(toast).toHaveBeenCalledWith("bob → maintainer", "ok"));
    expect(api.createGrant).toHaveBeenCalledWith({ org: "dev", namespace: "code-api" }, "bob", "admin", {
      replace: true,
    });
  });

  it("names the admin who changed a member's role while their request waits", async () => {
    signIn("ann", ["ADMIN"]);
    vi.mocked(api.listGrants).mockResolvedValue({
      // ann set fay's role after fay asked to maintain: the row is ann's grant, and the request stands.
      rows: [row("fay", "viewer", { pending_role: "admin", granted_by: "ann", pending_since: at })],
    } as never);
    render(dialog());
    const [, member] = (await screen.findAllByText("fay")).map((e) => e.closest("li") as HTMLElement);
    expect(member).toHaveTextContent(/Granted .* by ann · asked for maintainer/);
  });

  it("shows when a grant ends and why, and keeps both through a role change", async () => {
    signIn("ann", ["ADMIN"]);
    const ends = "2099-01-31T12:00:00Z";
    vi.mocked(api.listGrants).mockResolvedValue({
      rows: [row("bob", "viewer", { expires_at: ends, reason: "incident review" })],
    } as never);
    const user = userEvent.setup();
    render(dialog());
    const bob = (await screen.findByText("bob")).closest("li") as HTMLElement;
    expect(bob).toHaveTextContent(/Granted .* by ann · ends on Jan 31, 2099, 12:00 UTC/);
    expect(bob).toHaveTextContent("incident review");
    await user.click(screen.getByLabelText("Role for bob"));
    await user.click(await screen.findByText("Maintainer"));
    await waitFor(() =>
      expect(api.createGrant).toHaveBeenCalledWith({ org: "dev", namespace: "code-api" }, "bob", "admin", {
        replace: true,
        expiresAt: ends,
        reason: "incident review",
      }),
    );
  });

  it("removes the end date of a grant, keeping its role and reason", async () => {
    signIn("ann", ["ADMIN"]);
    vi.mocked(api.listGrants).mockResolvedValue({
      rows: [
        row("bob", "admin", { expires_at: "2099-01-31T12:00:00Z", reason: "incident review" }),
        row("cy", "viewer"),
      ],
    } as never);
    const user = userEvent.setup();
    render(dialog());
    await screen.findByText("cy");
    // Only a grant that ends has the control.
    expect(screen.queryByRole("button", { name: "Remove the end date of cy's access" })).toBeNull();
    await user.click(screen.getByRole("button", { name: "Remove the end date of bob's access" }));
    await waitFor(() =>
      expect(api.createGrant).toHaveBeenCalledWith({ org: "dev", namespace: "code-api" }, "bob", "admin", {
        replace: true,
        reason: "incident review",
      }),
    );
    expect(toast).toHaveBeenCalledWith("bob keeps maintainer access with no end date", "ok");
  });

  // An org admin's own reach covers no repository (`authz._reach_covers`), and
  // platform_admin gives no reach: its rows decide who changes its readers.
  it("keeps a platform admin with no grant there from changing the readers, and says what it needs", async () => {
    useStore.setState({
      whoami: { authenticated: true, subject: "pat", org: "dev", roles: ["PLATFORM_ADMIN"], reads_org: true },
    });
    vi.mocked(api.listGrants).mockResolvedValue({
      rows: [row("carol", "admin"), row("bob", "viewer"), row("dan", "viewer", { status: "pending" })],
    } as never);
    const user = userEvent.setup();
    render(dialog());
    await screen.findByText("bob");
    const line = "Needs maintainer on code-api. A maintainer of it can grant that.";
    const add = screen.getByRole("button", { name: "Add reader" });
    await waitFor(() => expect(add).toHaveAccessibleDescription(line));
    const controls = [
      add,
      screen.getByRole("button", { name: /^Approve as/ }),
      screen.getByRole("button", { name: "Reject" }),
    ];
    for (const b of controls) {
      expect(b).toHaveAttribute("aria-disabled", "true");
      await user.click(b);
    }
    expect(screen.queryByLabelText("Role for bob")).toBeNull();
    expect(api.approveGrant).not.toHaveBeenCalled();
    expect(api.createGrant).not.toHaveBeenCalled();
  });

  // The gate admits an org admin's own token to the ops that administer access on a
  // repository of its org (`authz._administers_access`). Pins the other side of the case
  // above, that the readers stay this caller's to change.
  it("lets an org admin's own token change the readers with no grant there", async () => {
    useStore.setState({
      whoami: {
        authenticated: true,
        subject: "olga",
        org: "dev",
        roles: ["ORG_ADMIN"],
        reads_org: true,
        org_reach: true,
      },
    });
    vi.mocked(api.listGrants).mockResolvedValue({ rows: [row("carol", "admin"), row("bob", "viewer")] } as never);
    render(dialog());
    await screen.findByText("bob");
    expect(screen.getByRole("button", { name: "Add reader" })).not.toHaveAttribute("aria-disabled", "true");
    expect(screen.getByLabelText("Role for bob")).toBeInTheDocument();
  });

  it("words a reader's view of a maintainer, and the withdrawal of their own request", async () => {
    signIn("eve", []);
    vi.mocked(api.listGrants).mockResolvedValue({
      rows: [row("carol", "admin"), row("eve", "viewer", { pending_role: "admin", granted_by: "eve" })],
    } as never);
    const user = userEvent.setup();
    render(dialog());
    const carol = (await screen.findByText("carol")).closest("li") as HTMLElement;
    expect(within(carol).getByText("maintainer")).toBeInTheDocument();
    expect(within(carol).getByLabelText("Maintainer")).toBeInTheDocument();
    await user.click(await screen.findByRole("button", { name: "Withdraw" }));
    await waitFor(() => expect(toast).toHaveBeenCalledWith("Withdrew maintainer request", "ok"));
    expect(confirm.mock.calls[0][0].title).toMatch(/^Withdraw your maintainer request on /);
    expect(confirm.mock.calls[0][0].message).toBe(
      "Keeps your current access; the request just leaves the maintainer queue.",
    );
  });
});
