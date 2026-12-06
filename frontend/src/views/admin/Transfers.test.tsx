import { cleanup, fireEvent, render, screen, waitFor } from "../../test/rtl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { Transfer } from "../../api/instance";
import { useStore } from "../../lib/state";

const api = vi.hoisted(() => ({
  listTransfers: vi.fn(),
  exportOrgs: vi.fn(),
  importBundle: vi.fn(),
  deleteTransfer: vi.fn(),
  uploadBundle: vi.fn(),
  downloadBundle: vi.fn(),
}));
vi.mock("../../api/instance", async (orig) => ({ ...(await orig<typeof import("../../api/instance")>()), ...api }));
// The confirm dialog renders in the app shell, not here: every confirmation says yes.
vi.mock("../../components/ConfirmDialog", () => ({ confirmAction: vi.fn().mockResolvedValue(true) }));

import { Transfers } from "./Transfers";

const transfer = (over: Partial<Transfer>): Transfer => ({
  id: "t1",
  kind: "export",
  status: "ready",
  requested_by: "human:root@example.com",
  orgs: ["acme"],
  namespaces: [],
  bundle_id: "",
  map_yaml: "",
  apply: false,
  expect_plan: "",
  parts: 2,
  size: 5_000_000,
  sha256: "ab",
  result: {},
  error: "",
  attempts: 1,
  created_at: "2026-01-02T03:04:05Z",
  updated_at: "2026-01-02T03:04:05Z",
  expires_at: "2026-01-05T03:04:05Z",
  ...over,
});

const PLANNED = transfer({
  id: "t2",
  kind: "import",
  status: "done",
  bundle_id: "t1",
  map_yaml: "orgs: {acme: acme-eu}",
  result: { plan: ["  namespace acme/n → create acme-eu/n", "plan d1"], digest: "d1" },
});

beforeEach(() => {
  api.listTransfers.mockResolvedValue([PLANNED, transfer({})]);
  api.exportOrgs.mockResolvedValue(transfer({ status: "queued" }));
  api.importBundle.mockResolvedValue(transfer({ kind: "import", status: "queued" }));
  useStore.setState({ whoami: { authenticated: true, roles: ["platform_admin"] } as never });
});
afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe("Transfers", () => {
  it("is a platform admin's alone", () => {
    useStore.setState({ whoami: { authenticated: true, roles: ["org_admin"] } as never });
    render(<Transfers />);
    expect(screen.getByText("Platform admins only")).toBeInTheDocument();
    expect(api.listTransfers).not.toHaveBeenCalled();
  });

  it("exports the orgs and namespaces named", async () => {
    render(<Transfers />);
    fireEvent.click(await screen.findByRole("button", { name: "Export orgs" }));
    fireEvent.change(screen.getByLabelText("Orgs (comma separated)"), { target: { value: "acme, beta" } });
    fireEvent.change(screen.getByLabelText(/Only these namespaces/), { target: { value: "shop" } });
    fireEvent.click(screen.getByRole("button", { name: "Export" }));
    await waitFor(() => expect(api.exportOrgs).toHaveBeenCalledWith(["acme", "beta"], ["shop"]));
  });

  it("plans an import of a stored bundle with its map", async () => {
    render(<Transfers />);
    fireEvent.click((await screen.findAllByRole("button", { name: "Import" }))[0]);
    fireEvent.change(screen.getByLabelText(/Map file/), { target: { value: "orgs: {acme: b}" } });
    fireEvent.click(screen.getByRole("button", { name: "Plan import" }));
    await waitFor(() => expect(api.importBundle).toHaveBeenCalledWith("t1", "orgs: {acme: b}"));
  });

  it("shows an import's plan and applies the plan reviewed", async () => {
    render(<Transfers />);
    fireEvent.click((await screen.findAllByRole("button", { name: "Details" }))[0]);
    expect(await screen.findByText(/create acme-eu\/n/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Apply this plan" }));
    await waitFor(() => expect(api.importBundle).toHaveBeenCalledWith("t1", "orgs: {acme: acme-eu}", "d1"));
  });
});
