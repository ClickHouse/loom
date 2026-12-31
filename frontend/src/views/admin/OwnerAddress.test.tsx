import { cleanup, render, screen, waitFor } from "../../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { WhoAmI } from "../../api";
import * as api from "../../api/orgOwner";
import { toast } from "../../components/Toast";
import { ApiError } from "../../lib/errors";
import { OwnerAddress } from "./OwnerAddress";

vi.mock("../../components/Toast", () => ({ toast: vi.fn(), toastError: vi.fn(), ToastViewport: () => null }));
vi.mock("../../api/orgOwner", () => ({ getOrgOwner: vi.fn(), setOrgOwner: vi.fn() }));

const orgAdmin: WhoAmI = { authenticated: true, subject: "ann@x.com", org: "acme", roles: ["org_admin"] };

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe("OwnerAddress", () => {
  it("shows the org's owner address and saves a new one", async () => {
    vi.mocked(api.getOrgOwner).mockResolvedValue({ org: "acme", owner_email: "ann@x.com" });
    vi.mocked(api.setOrgOwner).mockResolvedValue({ org: "acme", owner_email: "bob@x.com", changed: true });
    render(<OwnerAddress org="acme" whoami={orgAdmin} />);
    expect(await screen.findByText("ann@x.com")).toBeInTheDocument();
    expect(api.getOrgOwner).toHaveBeenCalledWith("acme", expect.anything());
    const save = screen.getByRole("button", { name: "Save address" });
    expect(save).toBeDisabled();
    await userEvent.type(screen.getByLabelText("New owner address"), " Bob@x.com ");
    await userEvent.click(save);
    await waitFor(() => expect(api.setOrgOwner).toHaveBeenCalledWith("acme", "Bob@x.com"));
    expect(await screen.findByText("bob@x.com")).toBeInTheDocument();
    expect(toast).toHaveBeenCalledWith("The owner address of acme is now bob@x.com", "ok");
  });

  it("says when the address sent already was the org's", async () => {
    vi.mocked(api.getOrgOwner).mockResolvedValue({ org: "acme", owner_email: "ann@x.com" });
    vi.mocked(api.setOrgOwner).mockResolvedValue({ org: "acme", owner_email: "ann@x.com", changed: false });
    render(<OwnerAddress org="acme" whoami={orgAdmin} />);
    await userEvent.type(await screen.findByLabelText("New owner address"), "ANN@x.com");
    await userEvent.click(screen.getByRole("button", { name: "Save address" }));
    await waitFor(() => expect(toast).toHaveBeenCalledWith("ann@x.com already was the owner address of acme", "ok"));
  });

  it("offers the change to an org admin who also runs the deployment, on their own sign-in", async () => {
    // platform_admin neither adds to nor takes from the org admin's own reach.
    vi.mocked(api.getOrgOwner).mockResolvedValue({ org: "acme", owner_email: "ann@x.com" });
    render(<OwnerAddress org="acme" whoami={{ ...orgAdmin, roles: ["org_admin", "platform_admin"] }} />);
    expect(await screen.findByText("ann@x.com")).toBeInTheDocument();
    expect(screen.getByLabelText("New owner address")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Save address" })).toBeInTheDocument();
  });

  it.each([
    ["a delegated org admin token", { ...orgAdmin, delegated: true }],
    ["a scoped org admin token", { ...orgAdmin, ns_roles: { team: "admin" } }],
    ["another org's org admin token", { ...orgAdmin, org: "other" }],
    ["a platform admin's sign-in without org_admin", { ...orgAdmin, roles: ["writer", "platform_admin"] }],
  ])("offers %s no change", async (_, whoami: WhoAmI) => {
    vi.mocked(api.getOrgOwner).mockResolvedValue({ org: "acme", owner_email: "ann@x.com" });
    render(<OwnerAddress org="acme" whoami={whoami} />);
    expect(await screen.findByText("ann@x.com")).toBeInTheDocument();
    expect(screen.queryByLabelText("New owner address")).toBeNull();
    expect(screen.queryByRole("button", { name: "Save address" })).toBeNull();
  });

  it("shows the address with sign-in off, where the server refuses the change, and says the change needs sign-in on", async () => {
    vi.mocked(api.getOrgOwner).mockResolvedValue({ org: "acme", owner_email: "ann@x.com" });
    render(<OwnerAddress org="acme" whoami={{ authenticated: false }} />);
    expect(await screen.findByText("ann@x.com")).toBeInTheDocument();
    expect(screen.getByText("Changing it needs a server with sign-in on.")).toBeInTheDocument();
    expect(screen.queryByLabelText("New owner address")).toBeNull();
  });

  it("says when the org has none", async () => {
    vi.mocked(api.getOrgOwner).mockResolvedValue({ org: "acme", owner_email: "" });
    render(<OwnerAddress org="acme" whoami={orgAdmin} />);
    expect(await screen.findByText("acme has no owner address.")).toBeInTheDocument();
  });

  it("says a deployment with no org directory keeps no owner address and offers no change", async () => {
    vi.mocked(api.getOrgOwner).mockRejectedValue(new ApiError({ status: 503, code: "ORG_REGISTRY_UNAVAILABLE" }));
    render(<OwnerAddress org="acme" whoami={orgAdmin} />);
    expect(await screen.findByText(/keeps no org directory, so no owner address/)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
    expect(screen.queryByLabelText("New owner address")).toBeNull();
  });

  it("says when the address could not be read", async () => {
    vi.mocked(api.getOrgOwner).mockRejectedValue(new Error("down"));
    render(<OwnerAddress org="acme" whoami={orgAdmin} />);
    expect(await screen.findByText("Couldn't load the owner address")).toBeInTheDocument();
  });
});
