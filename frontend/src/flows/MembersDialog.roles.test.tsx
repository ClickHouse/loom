/** A member who is not an admin of the namespace sees the admin's controls, unavailable,
 *  with the role they need; an admin uses them. */
import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, fireEvent, waitFor } from "../test/rtl";
import { MembersDialog } from "./MembersDialog";
import { useStore } from "../lib/state";
import * as api from "../api";

vi.mock("../api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../api")>();
  return {
    ...actual,
    listGrants: vi.fn(),
    listMine: vi.fn(),
    approveGrant: vi.fn(async () => ({})),
    revokeGrant: vi.fn(async () => ({})),
  };
});

const NEEDS = "Needs admin on team. An admin of it can grant that.";
const at = "2026-09-17T14:50:28Z";
const ROWS = [
  { subject: "bob", role: "viewer", status: "pending", pending_since: at, granted_at: at, granted_by: "bob" },
  { subject: "carol", role: "writer", status: "active", granted_at: at, granted_by: "alice" },
  { subject: "viewer-me", role: "viewer", status: "active", granted_at: at, granted_by: "alice" },
];

// An admin claim here is a `*` claim, which the server admits past what the token names
// (`reads_org`).
const signIn = (subject: string, roles: string[]) => {
  const star = roles.includes("ADMIN");
  useStore.setState({
    whoami: { authenticated: true, subject, org: "dev", roles, namespaces: star ? ["*"] : undefined, reads_org: star },
  });
};

beforeEach(() => {
  vi.clearAllMocks();
  vi.mocked(api.listGrants).mockResolvedValue({ rows: ROWS } as never);
  // list_mine is unread unless a case puts its rows in the store.
  vi.mocked(api.listMine).mockRejectedValue(new Error("unread"));
  useStore.setState({ myNamespaces: null });
});

describe("MembersDialog for a member who is not an admin", () => {
  it("shows Approve, Reject, Remove and Add member unavailable, with the role they need, and sends nothing", async () => {
    signIn("viewer-me", ["VIEWER"]);
    render(<MembersDialog open onOpenChange={() => {}} org="dev" namespace="team" />);
    const approve = await screen.findByRole("button", { name: "Approve as viewer" });
    for (const name of ["Approve as viewer", "Reject", "Remove carol", "Add member"]) {
      const control = screen.getByRole("button", { name });
      expect(control).toHaveAttribute("aria-disabled", "true");
      expect(control).toHaveAccessibleDescription(NEEDS);
    }
    // The member's role stays as text; nobody's own row offers a Remove.
    expect(screen.queryByRole("combobox", { name: "Role for carol" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Remove viewer-me" })).toBeNull();
    fireEvent.click(approve);
    fireEvent.click(screen.getByRole("button", { name: "Remove carol" }));
    fireEvent.click(screen.getByRole("button", { name: "Add member" }));
    expect(api.approveGrant).not.toHaveBeenCalled();
    expect(api.revokeGrant).not.toHaveBeenCalled();
    expect(screen.queryByLabelText(/member to add/)).toBeNull();
  });

  it("still lets an admin approve and add", async () => {
    signIn("alice", ["ADMIN"]);
    render(<MembersDialog open onOpenChange={() => {}} org="dev" namespace="team" />);
    const approve = await screen.findByRole("button", { name: "Approve as viewer" });
    expect(approve).not.toHaveAttribute("aria-disabled");
    fireEvent.click(approve);
    await waitFor(() => expect(api.approveGrant).toHaveBeenCalled());
    fireEvent.click(screen.getByRole("button", { name: "Add member" }));
    expect(await screen.findByLabelText(/member to add/)).toBeInTheDocument();
  });
});

describe("MembersDialog for a token scoped per namespace", () => {
  it("says the role it needs when the token's subject holds a direct grant, which caps it", async () => {
    // viewer-me holds a direct viewer grant (ROWS); carol a writer one.
    signIn("carol", []);
    render(<MembersDialog open onOpenChange={() => {}} org="dev" namespace="team" />);
    await screen.findByRole("button", { name: "Approve as viewer" });
    expect(screen.getByRole("button", { name: "Add member" })).toHaveAccessibleDescription(NEEDS);
  });

  it("names the repository when the server decides for one", async () => {
    signIn("stranger", []);
    render(
      <MembersDialog
        open
        onOpenChange={() => {}}
        org="dev"
        namespace="code-acme-api-main"
        kind="code"
        label="acme/api @ main"
      />,
    );
    await screen.findByRole("button", { name: /^Approve as/ });
    expect(screen.getByRole("button", { name: "Add reader" })).toHaveAccessibleDescription(
      "The server decides this token's access to acme/api @ main; it does not show here.",
    );
  });

  it("keeps the admin's controls shut where the subject admins it and the token acts as less", async () => {
    // alice holds an admin grant on team (the list below); this token acts as viewer there.
    useStore.setState({
      whoami: { authenticated: true, subject: "alice", org: "dev", roles: [], ns_roles: { team: "viewer" } },
      myNamespaces: [{ namespace: "team", role: "admin", status: "active", token_role: "viewer" }] as never,
    });
    const admin = { subject: "alice", role: "admin", status: "active", granted_at: at, granted_by: "alice" };
    vi.mocked(api.listGrants).mockResolvedValue({ rows: [...ROWS, admin] } as never);
    render(<MembersDialog open onOpenChange={() => {}} org="dev" namespace="team" />);
    await screen.findByRole("button", { name: "Approve as viewer" });
    const add = screen.getByRole("button", { name: "Add member" });
    expect(add).toHaveAttribute("aria-disabled", "true");
    expect(add).toHaveAccessibleDescription(
      "Needs admin on team. This token acts as viewer there: its own role, and any grant it acts within there, limit it.",
    );
  });

  it("says the server decides when the token's subject holds no grant here", async () => {
    signIn("stranger", []);
    render(<MembersDialog open onOpenChange={() => {}} org="dev" namespace="team" />);
    await screen.findByRole("button", { name: "Approve as viewer" });
    expect(screen.getByRole("button", { name: "Add member" })).toHaveAccessibleDescription(
      "The server decides this token's access to team; it does not show here.",
    );
  });
});

describe("MembersDialog for a flat admin claim over named namespaces", () => {
  const flat = (subject: string) => ({
    authenticated: true,
    subject,
    org: "dev",
    roles: ["ADMIN"],
    namespaces: ["team"],
    reads_org: false,
  });
  // The row list_mine answers for a namespace the token names where its subject holds no grant.
  const claimOnly = [{ namespace: "team", role: "jwt", status: "active", token_role: "admin" }] as never;
  const dialog = () => <MembersDialog open onOpenChange={() => {}} org="dev" namespace="team" />;

  it("offers the admin's controls where list_mine reads the claim as admin and no grant row caps it", async () => {
    useStore.setState({ whoami: flat("dana"), myNamespaces: claimOnly });
    render(dialog());
    expect(await screen.findByRole("button", { name: "Approve as viewer" })).not.toHaveAttribute("aria-disabled");
    expect(screen.getByRole("button", { name: "Add member" })).not.toHaveAttribute("aria-disabled");
  });

  it("holds them back under a grant row of its subject's, whatever list_mine read before that row", async () => {
    // viewer-me holds a viewer grant (ROWS), which caps the claim.
    useStore.setState({ whoami: flat("viewer-me"), myNamespaces: claimOnly });
    render(dialog());
    await screen.findByRole("button", { name: "Approve as viewer" });
    const add = screen.getByRole("button", { name: "Add member" });
    expect(add).toHaveAttribute("aria-disabled", "true");
    expect(add).toHaveAccessibleDescription(NEEDS);
  });

  it("says its access could not be checked while list_mine is unread, not the role it needs", async () => {
    useStore.setState({ whoami: flat("dana") });
    render(dialog());
    await screen.findByRole("button", { name: "Approve as viewer" });
    await waitFor(() =>
      expect(screen.getByRole("button", { name: "Add member" })).toHaveAccessibleDescription(
        "Couldn't check your access to team.",
      ),
    );
    expect(screen.getByRole("button", { name: "Add member" })).toHaveAttribute("aria-disabled", "true");
  });
});

describe("MembersDialog for a repository", () => {
  it("tells a reader each control needs a maintainer, naming the repository", async () => {
    signIn("viewer-me", ["VIEWER"]);
    render(
      <MembersDialog
        open
        onOpenChange={() => {}}
        org="dev"
        namespace="code-acme-api-main"
        kind="code"
        label="acme/api @ main"
      />,
    );
    await screen.findByRole("button", { name: /^Approve as/ });
    const line = "Needs maintainer on acme/api @ main. A maintainer of it can grant that.";
    for (const name of [/^Approve as/, /^Reject$/, /^Remove carol$/, /^Add reader$/])
      expect(screen.getByRole("button", { name })).toHaveAccessibleDescription(line);
  });
});
