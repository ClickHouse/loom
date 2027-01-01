import { cleanup, render, screen, waitFor, within } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { WhoAmI } from "../api";
import * as api from "../api/orgIdentity";
import type { OrgIdentitySource } from "../api/orgIdentity";
import { confirmAction } from "../components/ConfirmDialog";
import { ApiError } from "../lib/errors";
import { useStore } from "../lib/state";
import { resetNamespaceRoleCache } from "../lib/namespaceRole";
import { Setup } from "./Setup";

vi.mock("../components/ConfirmDialog", () => ({ confirmAction: vi.fn(async () => true) }));
vi.mock("../api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../api")>();
  return {
    ...actual,
    listTokens: vi.fn(async () => []),
    listMine: vi.fn(async () => []),
    listCodeRepos: vi.fn(async () => []),
    listBlacklist: vi.fn(async () => ({ rows: [] })),
  };
});
vi.mock("../api/orgIdentity", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../api/orgIdentity")>();
  return {
    ...actual,
    getOrgIdentitySource: vi.fn(),
    setOrgIdentitySource: vi.fn(),
    clearOrgIdentitySource: vi.fn(),
  };
});

const WAIT = { timeout: 5000 };
const NONE: OrgIdentitySource = {
  org: "acme",
  namespace: null,
  name: null,
  last_complete_turn_at: null,
  kept_out: null,
  depth_cut: null,
  cycle_cut: null,
};
const DIRECTORY: OrgIdentitySource = {
  org: "acme",
  namespace: "it",
  name: "directory",
  last_complete_turn_at: "2026-03-04T10:00:00Z",
  kept_out: 0,
  depth_cut: 2,
  cycle_cut: 0,
};

/** Signs in with `roles` on a token of acme, or of the org `token` names, and opens acme. */
function seed(roles: string[], token: Partial<WhoAmI> = {}) {
  useStore.setState({
    authed: true,
    whoami: { authenticated: true, subject: "admin@example.com", org: "acme", roles, namespaces: [], ...token },
    myNamespaces: [],
    identity: { org: "acme", namespace: "team", agent: "loom-ui" },
    view: "setup",
  });
}

beforeEach(() => {
  window.history.replaceState(null, "", "/settings?tab=identity");
  resetNamespaceRoleCache();
  vi.stubGlobal(
    "fetch",
    vi.fn(async () => new Response("{}", { status: 200 })),
  );
});
afterEach(() => {
  cleanup();
  vi.clearAllMocks();
  vi.unstubAllGlobals();
  useStore.setState({ whoami: null, myNamespaces: null, identity: null });
});

describe("Settings identity", () => {
  it("is not offered to a namespace admin", async () => {
    seed(["admin"]);
    render(<Setup />);
    expect(
      await screen.findByText("The org identity source is managed by an org admin.", undefined, WAIT),
    ).toBeVisible();
    expect(screen.queryByRole("tab", { name: "Identity" })).toBeNull();
    expect(api.getOrgIdentitySource).not.toHaveBeenCalled();
  });

  // Fails when an org admin of another org is offered the tab: org.identity_source is
  // ORG_ADMIN, whose gate (`authz.org_admin_of`) asks a token of the org it reads.
  it("is not offered in an org the token does not administer", async () => {
    seed(["writer", "platform_admin", "org_admin"], { org: "ops", org_reach: true });
    render(<Setup />);
    expect(
      await screen.findByText("The org identity source is managed by an org admin.", undefined, WAIT),
    ).toBeVisible();
    expect(screen.queryByRole("tab", { name: "Identity" })).toBeNull();
    expect(api.getOrgIdentitySource).not.toHaveBeenCalled();
  });

  it("is offered to the same token in its own org", async () => {
    vi.mocked(api.getOrgIdentitySource).mockResolvedValue(DIRECTORY);
    seed(["writer", "platform_admin", "org_admin"], { org_reach: true });
    render(<Setup />);
    expect(await screen.findByText("it / directory", undefined, WAIT)).toBeInTheDocument();
    expect(screen.getByRole("tab", { name: "Identity" })).toBeInTheDocument();
    expect(api.getOrgIdentitySource).toHaveBeenCalledWith("acme", expect.anything());
  });

  it("shows the designated source and its last turn's cuts", async () => {
    vi.mocked(api.getOrgIdentitySource).mockResolvedValue(DIRECTORY);
    seed(["org_admin"]);
    render(<Setup />);
    expect(await screen.findByText("it / directory", undefined, WAIT)).toBeInTheDocument();
    expect(screen.getByText("2 links between nested groups cut at the depth bound")).toBeInTheDocument();
    expect(screen.queryByText(/cycles of nested groups cut/)).toBeNull();
    expect(api.getOrgIdentitySource).toHaveBeenCalledWith("acme", expect.anything());
  });

  it("names a missing source and a source with no identity stream under its name", async () => {
    vi.mocked(api.getOrgIdentitySource).mockResolvedValue(NONE);
    vi.mocked(api.setOrgIdentitySource)
      .mockRejectedValueOnce(new ApiError({ status: 404, code: "SOURCE_NOT_FOUND" }))
      .mockRejectedValueOnce(
        new ApiError({ status: 422, code: "VALIDATION_ERROR", detail: { reason: "identity_stream_off" } }),
      )
      .mockResolvedValueOnce(DIRECTORY);
    seed(["org_admin"]);
    render(<Setup />);
    await userEvent.click(await screen.findByRole("button", { name: "Set…" }, WAIT));
    const dialog = await screen.findByRole("dialog");
    const collection = within(dialog).getByLabelText("Collection");
    await userEvent.clear(collection);
    await userEvent.type(collection, "it");
    const name = within(dialog).getByLabelText("Source name");
    await userEvent.type(name, "directory");
    const set = within(dialog).getByRole("button", { name: "Set" });

    await userEvent.click(set);
    expect(await within(dialog).findByText("No source named directory in it.")).toBeInTheDocument();
    expect(name).toHaveAttribute("aria-invalid", "true");

    await userEvent.click(set);
    expect(await within(dialog).findByText(/turn on its identity stream first/)).toBeInTheDocument();

    await userEvent.click(set);
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(api.setOrgIdentitySource).toHaveBeenLastCalledWith("acme", "it", "directory");
    expect(screen.getByText("it / directory")).toBeInTheDocument();
  });

  it("clears the designation only once confirmed", async () => {
    vi.mocked(api.getOrgIdentitySource).mockResolvedValue(DIRECTORY);
    vi.mocked(api.clearOrgIdentitySource).mockResolvedValue(NONE);
    vi.mocked(confirmAction).mockResolvedValueOnce(false);
    seed(["org_admin"]);
    render(<Setup />);
    const clear = await screen.findByRole("button", { name: "Clear" }, WAIT);
    await userEvent.click(clear);
    expect(api.clearOrgIdentitySource).not.toHaveBeenCalled();

    await userEvent.click(clear);
    expect(await screen.findByText("No source is designated.")).toBeInTheDocument();
    expect(api.clearOrgIdentitySource).toHaveBeenCalledWith("acme");
  });
});
