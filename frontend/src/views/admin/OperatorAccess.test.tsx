import { cleanup, render, screen, waitFor } from "../../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { WhoAmI } from "../../api";
import * as grants from "../../api/grants";
import * as platform from "../../api/platformGrants";
import { confirmAction } from "../../components/ConfirmDialog";
import { OperatorAccess } from "./OperatorAccess";

vi.mock("../../components/ConfirmDialog", () => ({ confirmAction: vi.fn(async () => true) }));
vi.mock("../../components/Toast", () => ({ toast: vi.fn(), toastError: vi.fn(), ToastViewport: () => null }));
vi.mock("../../api/grants", () => ({ createGrant: vi.fn(async () => ({})), revokeGrant: vi.fn(async () => ({})) }));
vi.mock("../../api/platformGrants", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../../api/platformGrants")>();
  return { ...actual, listPlatformGrants: vi.fn() };
});

const orgAdmin: WhoAmI = { authenticated: true, subject: "ann@x.com", org: "acme", roles: ["org_admin"] };

const GRANT: platform.PlatformGrant = {
  namespace: "support",
  subject: "platform:ops-1",
  role: "viewer",
  granted_by: "alice",
  granted_at: "2026-01-01 10:00:00",
  expires_at: "2026-01-08 10:00:00",
  reason: "ticket 42",
};

beforeEach(() => {
  vi.mocked(platform.listPlatformGrants).mockResolvedValue({ org: "acme", grants: [GRANT], truncated: false });
});
afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe("OperatorAccess", () => {
  it("lists the org's live grants and ends one once confirmed", async () => {
    render(<OperatorAccess org="acme" whoami={orgAdmin} />);
    expect(await screen.findByText("platform:ops-1")).toBeInTheDocument();
    expect(screen.getByText("ticket 42")).toBeInTheDocument();
    expect(platform.listPlatformGrants).toHaveBeenCalledWith("acme", expect.anything());
    await userEvent.click(screen.getByRole("button", { name: "End access" }));
    expect(confirmAction).toHaveBeenCalledWith(expect.objectContaining({ danger: true }));
    await waitFor(() =>
      expect(grants.revokeGrant).toHaveBeenCalledWith({ org: "acme", namespace: "support" }, "platform:ops-1"),
    );
  });

  it("gives a grant spelled platform:<subject>, with an expiry and the reason", async () => {
    vi.mocked(platform.listPlatformGrants).mockResolvedValue({ org: "acme", grants: [], truncated: false });
    render(<OperatorAccess org="acme" whoami={orgAdmin} />);
    expect(await screen.findByText("No operator reaches a namespace of acme.")).toBeInTheDocument();
    const give = screen.getByRole("button", { name: "Give access" });
    expect(give).toBeDisabled();
    await userEvent.type(screen.getByLabelText("Namespace"), "support");
    await userEvent.type(screen.getByLabelText("Operator"), "platform:ops-1");
    expect(give).toBeDisabled();
    await userEvent.type(screen.getByLabelText("Reason (required)"), "ticket 42");
    const before = Date.now();
    await userEvent.click(give);
    await waitFor(() => expect(grants.createGrant).toHaveBeenCalled());
    const [scope, subject, role, opts] = vi.mocked(grants.createGrant).mock.calls[0];
    expect(scope).toEqual({ org: "acme", namespace: "support" });
    expect(subject).toBe("platform:ops-1");
    expect(role).toBe("viewer");
    expect(opts?.reason).toBe("ticket 42");
    const ends = Date.parse(opts?.expiresAt ?? "");
    expect(ends - before).toBeGreaterThan(6 * 86_400_000);
    expect(ends - before).toBeLessThanOrEqual(7 * 86_400_000 + 60_000);
  });

  it.each([
    ["a delegated", { ...orgAdmin, delegated: true }],
    ["a scoped", { ...orgAdmin, ns_roles: { team: "admin" } }],
  ])("reads nothing for %s org admin token and offers it no grant", async (_, whoami: WhoAmI) => {
    // org.platform_grants and grants.create of a platform grant refuse it
    // (`authz.org_reach`).
    render(<OperatorAccess org="acme" whoami={whoami} />);
    expect(
      await screen.findByText("Only an org admin of acme, signed in on their own token, lists them."),
    ).toBeInTheDocument();
    expect(
      screen.getByText("Only an org admin of acme, signed in on their own token, gives an operator access."),
    ).toBeInTheDocument();
    expect(platform.listPlatformGrants).not.toHaveBeenCalled();
    expect(screen.queryByRole("button", { name: "Give access" })).toBeNull();
    expect(screen.queryByLabelText("Operator")).toBeNull();
  });

  it("lists the grants with sign-in off, where the server refuses a grant, and offers no form", async () => {
    render(<OperatorAccess org="acme" whoami={{ authenticated: false }} />);
    expect(await screen.findByText("platform:ops-1")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "End access" })).toBeInTheDocument();
    expect(
      screen.getByText("Only an org admin of acme, signed in on their own token, gives an operator access."),
    ).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Give access" })).toBeNull();
    expect(screen.queryByLabelText("Operator")).toBeNull();
  });

  it("ends the longest grant short of the server's bound", () => {
    const now = Date.parse("2026-01-01T00:00:00Z");
    expect(platform.platformGrantExpiry(7, now)).toBe("2026-01-08T00:00:00.000Z");
    expect(platform.platformGrantExpiry(platform.PLATFORM_GRANT_DAYS, now)).toBe("2026-01-30T23:00:00.000Z");
  });

  it("says when the list could not be read", async () => {
    vi.mocked(platform.listPlatformGrants).mockRejectedValue(new Error("down"));
    render(<OperatorAccess org="acme" whoami={orgAdmin} />);
    expect(await screen.findByText("Couldn't load the operator grants")).toBeInTheDocument();
  });
});
