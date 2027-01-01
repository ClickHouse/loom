import { act, cleanup, render, screen, waitFor } from "../../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import * as api from "../../api/guardrails";
import * as terms from "../../api/screenTerms";
import type { ExtractionPolicy, OrgModelCalls, OrgPublicGrants } from "../../api/guardrails";
import { confirmAction } from "../../components/ConfirmDialog";
import { toast } from "../../components/Toast";
import { useStore } from "../../lib/state";
import { OrgGuardrails } from "./OrgGuardrails";

vi.mock("../../components/ConfirmDialog", () => ({ confirmAction: vi.fn(async () => true) }));
vi.mock("../../components/Toast", () => ({ toast: vi.fn(), toastError: vi.fn(), ToastViewport: () => null }));
vi.mock("../../api/guardrails", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../../api/guardrails")>();
  return {
    ...actual,
    getExtractionPolicy: vi.fn(),
    setExtractionPolicy: vi.fn(),
    clearExtractionPolicy: vi.fn(),
    getOrgModelCalls: vi.fn(),
    setOrgModelCalls: vi.fn(),
    getOrgPublicGrants: vi.fn(),
    setOrgPublicGrants: vi.fn(),
  };
});
vi.mock("../../api/screenTerms", () => ({ screenTermsList: vi.fn(), screenTermsSet: vi.fn() }));

const policy = (text: string): ExtractionPolicy => ({
  policy: text,
  updated_by: text ? "alice" : "",
  updated_at: null,
  effective: text,
});
const CALLS: OrgModelCalls = {
  enabled: true,
  reason: "",
  updated_by: "",
  updated_at: null,
  locked: false,
  locked_by: "",
};
// Off, as an org that never set it, with three collections and a repository granted to `public`.
const PUBLIC: OrgPublicGrants = {
  enabled: false,
  reason: "",
  updated_by: "",
  updated_at: null,
  collections: 3,
  repositories: 1,
};
const scope = { org: "acme", namespace: "team" };
/** An org admin of acme on a token they use themselves. */
const ORG_ADMIN = {
  authenticated: true,
  subject: "ops@acme.example",
  org: "acme",
  roles: ["org_admin"],
  org_reach: true,
};

beforeEach(() => {
  useStore.setState({ identity: { ...scope, agent: "loom-ui" } });
  vi.mocked(api.getExtractionPolicy).mockImplementation(async (_id, s) =>
    policy(s === "org" ? "Never store card numbers." : ""),
  );
  vi.mocked(api.getOrgModelCalls).mockResolvedValue(CALLS);
  vi.mocked(api.getOrgPublicGrants).mockResolvedValue(PUBLIC);
});
afterEach(() => {
  cleanup();
  vi.clearAllMocks();
  useStore.setState({ whoami: null });
});

describe("OrgGuardrails", () => {
  it("saves the namespace's rules and removes the org's", async () => {
    vi.mocked(api.setExtractionPolicy).mockResolvedValue(policy("No health data."));
    vi.mocked(api.clearExtractionPolicy).mockResolvedValue(policy(""));
    render(<OrgGuardrails />);
    const fields = await screen.findAllByLabelText(/^Rules for/);
    expect(fields[0]).toHaveValue("Never store card numbers.");
    await userEvent.type(fields[1], "No health data.");
    await userEvent.click(screen.getAllByRole("button", { name: "Save rules" })[1]);
    await waitFor(() =>
      expect(api.setExtractionPolicy).toHaveBeenCalledWith(
        expect.objectContaining(scope),
        "namespace",
        "No health data.",
      ),
    );
    // The org's rules are set, so its panel offers Remove; the namespace's only once saved.
    await userEvent.click(screen.getAllByRole("button", { name: "Remove" })[0]);
    expect(confirmAction).toHaveBeenCalledWith(
      expect.objectContaining({ title: "Remove the extraction rules for acme?", confirmLabel: "Remove", danger: true }),
    );
    await waitFor(() => expect(api.clearExtractionPolicy).toHaveBeenCalledWith(expect.objectContaining(scope), "org"));
    await waitFor(() => expect(toast).toHaveBeenCalledWith("Rules removed for acme", "ok"));
  });

  it("removes no rules when the confirmation is declined", async () => {
    vi.mocked(confirmAction).mockResolvedValueOnce(false);
    render(<OrgGuardrails />);
    await screen.findAllByLabelText(/^Rules for/);
    await userEvent.click(screen.getAllByRole("button", { name: "Remove" })[0]);
    await waitFor(() => expect(confirmAction).toHaveBeenCalled());
    expect(api.clearExtractionPolicy).not.toHaveBeenCalled();
  });

  it("keeps a save that lands after a namespace switch out of the new namespace's rules", async () => {
    let answer: (p: ExtractionPolicy) => void = () => {};
    vi.mocked(api.setExtractionPolicy).mockImplementationOnce(() => new Promise((r) => (answer = r)));
    render(<OrgGuardrails />);
    const field = (await screen.findAllByLabelText(/^Rules for/))[1];
    await userEvent.type(field, "No health data.");
    await userEvent.click(screen.getAllByRole("button", { name: "Save rules" })[1]);
    vi.mocked(api.getExtractionPolicy).mockImplementation(async (_id, s) =>
      policy(s === "org" ? "Never store card numbers." : "Other team's rule."),
    );
    act(() => useStore.setState({ identity: { ...scope, namespace: "other", agent: "loom-ui" } }));
    expect(await screen.findByLabelText("Rules for other")).toHaveValue("Other team's rule.");
    await act(async () => answer(policy("No health data.")));
    // The late answer names where it landed.
    expect(toast).toHaveBeenCalledWith("Rules saved for team", "ok");
    expect(screen.getByLabelText("Rules for other")).toHaveValue("Other team's rule.");
  });

  it("reads the outbound screen terms only when their panel is opened", async () => {
    vi.mocked(terms.screenTermsList).mockResolvedValue({
      terms: [{ term_id: "a".repeat(24), term: "Project Falcon", action: "block", author: "alice", created_at: "" }],
      detectors: {},
      count: 1,
      revision: "0123456789ab",
      next_after: "",
    });
    render(<OrgGuardrails />);
    await screen.findAllByLabelText(/^Rules for/);
    expect(terms.screenTermsList).not.toHaveBeenCalled();
    const toggle = screen.getByRole("button", { name: "Show the terms" });
    expect(toggle).toHaveAttribute("aria-expanded", "false");
    await userEvent.click(toggle);
    expect(toggle).toHaveAttribute("aria-expanded", "true");
    expect(toggle).toHaveAccessibleName("Hide the terms");
    expect(await screen.findByText("Project Falcon")).toBeInTheDocument();
    expect(terms.screenTermsList).toHaveBeenCalledTimes(1);
    await userEvent.click(toggle);
    expect(toggle).toHaveAttribute("aria-expanded", "false");
    expect(toggle).toHaveAccessibleName("Show the terms");
  });

  it("switches the org's model calls off only after a confirmation", async () => {
    vi.mocked(api.setOrgModelCalls).mockResolvedValue({ ...CALLS, enabled: false });
    // Public grants on, so the one "Off" is the model calls'.
    vi.mocked(api.getOrgPublicGrants).mockResolvedValue({ ...PUBLIC, enabled: true });
    render(<OrgGuardrails />);
    await userEvent.click(await screen.findByRole("switch", { name: "Model calls" }));
    expect(confirmAction).toHaveBeenCalledWith(expect.objectContaining({ danger: true }));
    await waitFor(() => expect(api.setOrgModelCalls).toHaveBeenCalledWith("acme", false, ""));
    await waitFor(() => expect(toast).toHaveBeenCalledWith("Model calls off for acme", "ok"));
    expect(await screen.findByText("Off")).toBeInTheDocument();
  });

  it("holds the switch under the lock for an org admin who is also a platform admin", async () => {
    // The page's op is the org admin's; the platform admin's switch is an admin route.
    useStore.setState({
      whoami: { authenticated: true, subject: "root", org: "acme", roles: ["org_admin", "platform_admin"] },
    });
    vi.mocked(api.getOrgModelCalls).mockResolvedValue({ ...CALLS, enabled: false, locked: true, locked_by: "root" });
    render(<OrgGuardrails />);
    expect(await screen.findByRole("switch", { name: "Model calls" })).toBeDisabled();
  });

  it("says a failed read failed, with Retry", async () => {
    vi.mocked(api.getOrgModelCalls).mockRejectedValueOnce(new Error("boom"));
    render(<OrgGuardrails />);
    await userEvent.click(await screen.findByRole("button", { name: "Retry" }));
    expect(await screen.findByRole("switch", { name: "Model calls" })).toBeInTheDocument();
  });

  it("lets an org admin switch calls off under the lock while they are on", async () => {
    vi.mocked(api.getOrgModelCalls).mockResolvedValue({ ...CALLS, enabled: true, locked: true, locked_by: "root" });
    render(<OrgGuardrails />);
    expect(await screen.findByRole("switch", { name: "Model calls" })).toBeEnabled();
    expect(screen.getByLabelText("Reason (sent with the switch)")).toBeInTheDocument();
  });

  it("holds the switch under a platform admin's lock", async () => {
    vi.mocked(api.getOrgModelCalls).mockResolvedValue({ ...CALLS, enabled: false, locked: true, locked_by: "root" });
    render(<OrgGuardrails />);
    expect(await screen.findByRole("switch", { name: "Model calls" })).toBeDisabled();
    expect(screen.getByText(/only they can switch them on/)).toBeInTheDocument();
    expect(screen.queryByLabelText("Reason (sent with the switch)")).toBeNull();
  });

  it("turns public grants on only after a confirmation that says who can then read what they name", async () => {
    useStore.setState({ whoami: ORG_ADMIN });
    vi.mocked(api.setOrgPublicGrants).mockResolvedValue({ ...PUBLIC, enabled: true, reason: "Partner docs" });
    render(<OrgGuardrails />);
    const toggle = await screen.findByRole("switch", { name: "Public grants" });
    expect(toggle).not.toBeChecked();
    expect(
      screen.getByText("3 collections and 1 repository hold a public grant, which serves nothing while this is off."),
    ).toBeInTheDocument();
    await userEvent.type(screen.getByLabelText("Reason (sent with the public grants switch)"), "Partner docs");
    await userEvent.click(toggle);
    expect(confirmAction).toHaveBeenCalledWith(
      expect.objectContaining({
        title: "Turn public grants on for acme?",
        message:
          "Collections and repositories granted readable outside the org can then be read by anyone a reply goes to, people outside the org included. 3 collections and 1 repository hold such a grant now. Labels whose removal depends on what the public reads may apply again, hiding some rows written from other places from readers who do not hold those places until this is turned back.",
        confirmLabel: "Turn on",
        danger: true,
      }),
    );
    await waitFor(() => expect(api.setOrgPublicGrants).toHaveBeenCalledWith("acme", true, "Partner docs"));
    await waitFor(() => expect(toast).toHaveBeenCalledWith("Public grants on for acme", "ok"));
    expect(await screen.findByRole("switch", { name: "Public grants" })).toBeChecked();
  });

  it("turns public grants off saying how many collections and repositories hold one", async () => {
    vi.mocked(api.getOrgPublicGrants).mockResolvedValue({ ...PUBLIC, enabled: true });
    vi.mocked(api.setOrgPublicGrants).mockResolvedValue(PUBLIC);
    render(<OrgGuardrails />);
    await userEvent.click(await screen.findByRole("switch", { name: "Public grants" }));
    expect(confirmAction).toHaveBeenCalledWith(
      expect.objectContaining({
        title: "Turn public grants off for acme?",
        message:
          "Grants readable outside the org stop serving. 3 collections and 1 repository hold such a grant now. The grants stay, and serve again when public grants are turned back on. Labels whose removal depends on what the public reads may apply again, hiding some rows written from other places from readers who do not hold those places until this is turned back.",
        confirmLabel: "Turn off",
      }),
    );
    await waitFor(() => expect(api.setOrgPublicGrants).toHaveBeenCalledWith("acme", false, ""));
    await waitFor(() => expect(toast).toHaveBeenCalledWith("Public grants off for acme", "ok"));
  });

  it.each([
    [{ collections: 0, repositories: 0 }, "No collection or repository holds a public grant."],
    [
      { collections: null, repositories: 1 },
      "How many collections and repositories hold a public grant could not be read.",
    ],
  ])("says %o in words, and confirms with no count", async (counts, line) => {
    useStore.setState({ whoami: ORG_ADMIN });
    vi.mocked(api.getOrgPublicGrants).mockResolvedValue({ ...PUBLIC, ...counts });
    vi.mocked(api.setOrgPublicGrants).mockResolvedValue({ ...PUBLIC, ...counts, enabled: true });
    render(<OrgGuardrails />);
    await userEvent.click(await screen.findByRole("switch", { name: "Public grants" }));
    expect(screen.getByText(line)).toBeInTheDocument();
    expect(confirmAction).toHaveBeenLastCalledWith(
      expect.objectContaining({
        message:
          "Collections and repositories granted readable outside the org can then be read by anyone a reply goes to, people outside the org included. Labels whose removal depends on what the public reads may apply again, hiding some rows written from other places from readers who do not hold those places until this is turned back.",
      }),
    );
    await userEvent.click(await screen.findByRole("switch", { name: "Public grants", checked: true }));
    expect(confirmAction).toHaveBeenLastCalledWith(
      expect.objectContaining({
        message:
          "Grants readable outside the org stop serving. The grants stay, and serve again when public grants are turned back on. Labels whose removal depends on what the public reads may apply again, hiding some rows written from other places from readers who do not hold those places until this is turned back.",
      }),
    );
  });

  it("says a failed read of the public grant setting failed, with Retry", async () => {
    vi.mocked(api.getOrgPublicGrants).mockRejectedValueOnce(new Error("boom"));
    render(<OrgGuardrails />);
    await userEvent.click(await screen.findByRole("button", { name: "Retry" }));
    expect(await screen.findByRole("switch", { name: "Public grants" })).toBeInTheDocument();
    expect(api.getOrgPublicGrants).toHaveBeenCalledTimes(2);
  });

  it("leaves public grants as they are when the confirmation is declined", async () => {
    useStore.setState({ whoami: ORG_ADMIN });
    vi.mocked(confirmAction).mockResolvedValueOnce(false);
    render(<OrgGuardrails />);
    await userEvent.click(await screen.findByRole("switch", { name: "Public grants" }));
    expect(confirmAction).toHaveBeenCalledTimes(1);
    expect(api.setOrgPublicGrants).not.toHaveBeenCalled();
    expect(screen.getByRole("switch", { name: "Public grants" })).not.toBeChecked();
  });

  it("lets an org admin on a scoped token turn public grants off, never on", async () => {
    useStore.setState({ whoami: { ...ORG_ADMIN, ns_roles: { team: "admin" }, org_reach: false } });
    const { unmount } = render(<OrgGuardrails />);
    expect(await screen.findByRole("switch", { name: "Public grants" })).toBeDisabled();
    expect(
      screen.getByText("Only an org admin signed in with their own account can turn public grants on."),
    ).toBeInTheDocument();
    expect(screen.queryByLabelText("Reason (sent with the public grants switch)")).toBeNull();
    unmount();
    vi.mocked(api.getOrgPublicGrants).mockResolvedValue({ ...PUBLIC, enabled: true });
    render(<OrgGuardrails />);
    expect(await screen.findByRole("switch", { name: "Public grants" })).toBeEnabled();
  });
});
