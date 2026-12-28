import { cleanup, render, screen, waitFor, within } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { axeViolations } from "../test/axe";
import * as api from "../api/sourcePush";
import type { PushStatus } from "../api/sourcePush";
import { ApiError } from "../lib/errors";
import { NotAppliedError } from "../lib/notApplied";
import { SourcePushDialog } from "./SourcePushDialog";

vi.mock("../api/sourcePush", async (importActual) => ({
  ...(await importActual<typeof import("../api/sourcePush")>()),
  sourcePushStatus: vi.fn(),
  configureSourcePush: vi.fn(),
  confirmSourcePush: vi.fn(),
}));
const source = { org: "org", namespace: "docs", name: "source" };
// What an admin types: no value shaped like a real secret is tracked.
const TYPED = "whsec_typed-in-the-dialog";
const disabled: PushStatus = {
  enabled: true,
  status: "disabled",
  provider: "notion",
  generation: "",
  callback_url: "",
  challenge_fingerprint: "",
  verification_token: "",
  channels: 0,
  expires_at: 0,
};
const pending: PushStatus = {
  ...disabled,
  status: "pending",
  generation: "generation",
  callback_url: "https://loom.example/hooks/knowledge/docs/id/generation?org=org",
};

beforeEach(() => {
  vi.resetAllMocks();
  vi.mocked(api.sourcePushStatus).mockResolvedValue(disabled);
});
afterEach(cleanup);

describe("SourcePushDialog", () => {
  it("pauses setup when the deployment opts out while keeping Disable available", async () => {
    const user = userEvent.setup();
    vi.mocked(api.sourcePushStatus).mockResolvedValue({ ...pending, enabled: false, status: "active" });
    vi.mocked(api.configureSourcePush).mockResolvedValue({ ...disabled, enabled: false });
    render(<SourcePushDialog {...source} kind="notion" onClose={() => {}} />);
    expect(await screen.findByText("Paused")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Start setup" })).toBeNull();
    await user.click(screen.getByRole("button", { name: "Disable push" }));
    expect(api.configureSourcePush).toHaveBeenCalledWith(source, false);
    await waitFor(() => expect(screen.queryByRole("button", { name: "Disable push" })).toBeNull());
    expect(screen.queryByRole("button", { name: "Start setup" })).toBeNull();
  });
  it("prepares a Linear address before asking for its secret and confirms the same setup", async () => {
    const user = userEvent.setup();
    vi.mocked(api.configureSourcePush).mockResolvedValue({ ...pending, provider: "linear" });
    vi.mocked(api.confirmSourcePush).mockResolvedValue({ ...pending, provider: "linear", status: "active" });
    render(<SourcePushDialog {...source} kind="linear" onClose={() => {}} />);
    await user.click(await screen.findByRole("button", { name: "Start setup" }));
    expect(api.configureSourcePush).toHaveBeenCalledWith(source, true, "provider");
    expect(await screen.findByText(pending.callback_url)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Refresh" })).toHaveFocus();
    // The field's description names the events the webhook needs.
    expect(screen.getByLabelText("Webhook signing secret", { exact: true })).toHaveAccessibleDescription(
      /subscribed to Documents and Projects.*ignores issue and comment events/,
    );
    await user.type(screen.getByLabelText("Webhook signing secret", { exact: true }), "signing-secret");
    expect(await axeViolations(document.body)).toEqual([]);
    await user.click(screen.getByRole("button", { name: "Enable push" }));
    expect(api.confirmSourcePush).toHaveBeenCalledWith(source, { ...pending, provider: "linear" }, "signing-secret");
    expect(await screen.findByText("Active")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Refresh" })).toHaveFocus();
    expect(screen.queryByDisplayValue("signing-secret")).toBeNull();
  });

  it("reveals a Notion token explicitly, then removes it after confirmation", async () => {
    const user = userEvent.setup();
    const inspected = { ...pending, challenge_fingerprint: "fingerprint" };
    const revealed = { ...inspected, verification_token: "verification-secret" };
    vi.mocked(api.sourcePushStatus).mockResolvedValueOnce(inspected).mockResolvedValueOnce(revealed);
    vi.mocked(api.confirmSourcePush).mockResolvedValue({ ...pending, status: "active" });
    render(<SourcePushDialog {...source} kind="notion" onClose={() => {}} />);
    expect(screen.queryByText("verification-secret")).toBeNull();
    await user.click(await screen.findByRole("button", { name: "Reveal verification token" }));
    expect(api.sourcePushStatus).toHaveBeenLastCalledWith(source, true);
    expect(
      screen.getByText(/subscribed to the page, database and data source events\. Loom ignores comment events/),
    ).toBeInTheDocument();
    expect(await screen.findByText("verification-secret")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Refresh" })).toHaveFocus();
    await user.click(screen.getByRole("button", { name: "I verified in Notion" }));
    expect(api.confirmSourcePush).toHaveBeenCalledWith(source, revealed);
    expect(await screen.findByText("Active")).toBeInTheDocument();
    expect(screen.queryByText("verification-secret")).toBeNull();
    expect(screen.getByRole("button", { name: "Refresh" })).toHaveFocus();
  });

  it.each([
    { status: "expired", enabled: true },
    { status: "expired", enabled: false },
    { status: "obsolete", enabled: true },
    { status: "obsolete", enabled: false },
  ])("retires $status Drive setup with deployment enabled=$enabled", async ({ status, enabled }) => {
    const user = userEvent.setup();
    vi.mocked(api.sourcePushStatus).mockResolvedValue({
      ...disabled,
      provider: "gdrive",
      status,
      enabled,
      generation: status === "expired" ? "generation" : "",
      channels: status === "expired" ? 1 : 0,
      expires_at: status === "expired" ? 1 : 0,
    });
    vi.mocked(api.configureSourcePush).mockResolvedValue({ ...disabled, provider: "gdrive", enabled });
    render(<SourcePushDialog {...source} kind="gdrive" onClose={() => {}} />);
    await screen.findByText(
      enabled ? (status === "expired" ? "Expired; set up again" : "Source changed; set up again") : "Paused",
    );
    expect(await axeViolations(document.body)).toEqual([]);
    await user.click(screen.getByRole("button", { name: "Disable push" }));
    expect(api.configureSourcePush).toHaveBeenCalledWith(source, false);
    await waitFor(() => expect(screen.queryByRole("button", { name: "Disable push" })).toBeNull());
    expect(screen.getByRole("button", { name: "Refresh" })).toHaveFocus();
  });

  it("shows when a notification last started a sync, and none yet before the first", async () => {
    const user = userEvent.setup();
    const delivered = "2026-01-01T09:30:00+00:00";
    // An older server answers without the field: that reads as none yet.
    vi.mocked(api.sourcePushStatus)
      .mockResolvedValueOnce({ ...pending, status: "active" })
      .mockResolvedValueOnce({ ...pending, status: "active", last_delivery_at: delivered });
    vi.mocked(api.configureSourcePush).mockResolvedValue({ ...disabled, last_delivery_at: "" });
    render(<SourcePushDialog {...source} kind="notion" onClose={() => {}} />);
    const label = "Last notification that started a sync";
    expect(await screen.findByText(label)).toBeInTheDocument();
    expect(screen.getByText("none yet")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Refresh" }));
    expect(await screen.findByText(new Date(delivered).toLocaleString())).toBeInTheDocument();
    expect(screen.queryByText("none yet")).toBeNull();
    expect(await axeViolations(document.body)).toEqual([]);
    // A setup that is off names no notification.
    await user.click(screen.getByRole("button", { name: "Disable push" }));
    expect(await screen.findByText("Disabled")).toBeInTheDocument();
    expect(screen.queryByText(label)).toBeNull();
  });

  it("moves focus to Refresh after disabling push", async () => {
    const user = userEvent.setup();
    vi.mocked(api.sourcePushStatus).mockResolvedValue({ ...pending, status: "active" });
    vi.mocked(api.configureSourcePush).mockResolvedValue(disabled);
    render(<SourcePushDialog {...source} kind="notion" onClose={() => {}} />);
    await user.click(await screen.findByRole("button", { name: "Disable push" }));
    expect(api.configureSourcePush).toHaveBeenCalledWith(source, false);
    expect(await screen.findByText("Disabled")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Refresh" })).toHaveFocus();
  });

  it("drops a late initial read after a refresh and setup complete", async () => {
    const user = userEvent.setup();
    let finishInitial: (status: PushStatus) => void = () => {};
    vi.mocked(api.sourcePushStatus)
      .mockReturnValueOnce(
        new Promise((resolve) => {
          finishInitial = resolve;
        }),
      )
      .mockResolvedValueOnce(disabled);
    vi.mocked(api.configureSourcePush).mockResolvedValue(pending);
    render(<SourcePushDialog {...source} kind="notion" onClose={() => {}} />);
    await user.click(screen.getByRole("button", { name: "Refresh" }));
    await user.click(await screen.findByRole("button", { name: "Start setup" }));
    expect(await screen.findByText("Waiting for verification")).toBeInTheDocument();
    finishInitial(disabled);
    await waitFor(() => expect(screen.getByText("Waiting for verification")).toBeInTheDocument());
    expect(screen.queryByRole("button", { name: "Start setup" })).toBeNull();
  });

  it("offers the Signing choice only where a kind takes more than one scheme", async () => {
    const user = userEvent.setup();
    vi.mocked(api.configureSourcePush).mockResolvedValue(pending);
    const { unmount } = render(<SourcePushDialog {...source} kind="linear" onClose={() => {}} />);
    const group = await screen.findByRole("radiogroup", { name: "Signing" });
    expect(
      within(group)
        .getAllByRole("radio")
        .map((r) => r.getAttribute("aria-label")),
    ).toEqual(["The provider's own signing", "Standard Webhooks"]);
    expect(await axeViolations(document.body)).toEqual([]);
    await user.click(within(group).getByRole("radio", { name: "Standard Webhooks" }));
    await user.click(screen.getByRole("button", { name: "Start setup" }));
    expect(api.configureSourcePush).toHaveBeenCalledWith(source, true, "standard_webhooks");
    unmount();
    // A chat source takes Standard Webhooks alone: one line, no choice.
    vi.mocked(api.configureSourcePush).mockClear();
    const chat = render(<SourcePushDialog {...source} kind="slack" onClose={() => {}} />);
    expect(await screen.findByText("Signing: Standard Webhooks")).toBeInTheDocument();
    expect(screen.queryByRole("radiogroup")).toBeNull();
    await user.click(screen.getByRole("button", { name: "Start setup" }));
    expect(api.configureSourcePush).toHaveBeenCalledWith(source, true, "standard_webhooks");
    chat.unmount();
    // A notion source keeps the provider's scheme and shows no Signing group.
    render(<SourcePushDialog {...source} kind="notion" onClose={() => {}} />);
    expect(await screen.findByRole("button", { name: "Start setup" })).toBeInTheDocument();
    expect(screen.queryByText(/Signing/)).toBeNull();
  });

  it("starts a new setup for an obsolete one with the scheme it had", async () => {
    const user = userEvent.setup();
    vi.mocked(api.sourcePushStatus).mockResolvedValue({
      ...disabled,
      status: "obsolete",
      provider: "linear",
      scheme: "standard_webhooks",
    });
    vi.mocked(api.configureSourcePush).mockResolvedValue(pending);
    render(<SourcePushDialog {...source} kind="linear" onClose={() => {}} />);
    const group = await screen.findByRole("radiogroup", { name: "Signing" });
    expect(within(group).getByRole("radio", { name: "Standard Webhooks" })).toBeChecked();
    await user.click(screen.getByRole("button", { name: "Start setup" }));
    expect(api.configureSourcePush).toHaveBeenCalledWith(source, true, "standard_webhooks");
  });

  it("says so when the server set up the provider's scheme in place of Standard Webhooks", async () => {
    const user = userEvent.setup();
    const labels = { scheme: "Standard Webhooks signing" };
    vi.mocked(api.configureSourcePush).mockRejectedValue(
      new NotAppliedError("knowledge.source.push_configure", ["scheme"], { labels }),
    );
    render(<SourcePushDialog {...source} kind="slack" onClose={() => {}} />);
    await user.click(await screen.findByRole("button", { name: "Start setup" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Not applied by this server: Standard Webhooks signing. Try again after the upgrade.",
    );
  });

  it("sends a Standard Webhooks secret once and never shows it", async () => {
    const user = userEvent.setup();
    const standard = { ...pending, provider: "slack", scheme: "standard_webhooks" };
    vi.mocked(api.sourcePushStatus).mockResolvedValue(standard);
    vi.mocked(api.confirmSourcePush).mockResolvedValue({ ...standard, status: "active" });
    render(<SourcePushDialog {...source} kind="slack" onClose={() => {}} />);
    expect(await screen.findByText(standard.callback_url)).toBeInTheDocument();
    const field = screen.getByLabelText("Signing secret (whsec_…)", { exact: true });
    expect(field).toHaveAttribute("type", "password");
    expect(field).toHaveAccessibleDescription(/the whsec_ secret it shows/);
    await user.type(field, TYPED);
    expect(await axeViolations(document.body)).toEqual([]);
    await user.click(screen.getByRole("button", { name: "Enable push" }));
    expect(api.confirmSourcePush).toHaveBeenCalledTimes(1);
    expect(api.confirmSourcePush).toHaveBeenCalledWith(source, standard, TYPED);
    expect(await screen.findByText("Active")).toBeInTheDocument();
    expect(screen.queryByDisplayValue(TYPED)).toBeNull();
    expect(document.body.textContent).not.toContain(TYPED);
  });

  it("shows the server's refusal of a secret and clears the field", async () => {
    const user = userEvent.setup();
    const standard = { ...pending, provider: "slack", scheme: "standard_webhooks" };
    const sentence = "the signing secret must be a whsec_ value of 24 to 64 bytes";
    vi.mocked(api.sourcePushStatus).mockResolvedValue(standard);
    vi.mocked(api.confirmSourcePush).mockRejectedValue(
      new ApiError({ status: 422, code: "VALIDATION_FAILED", message: sentence }),
    );
    render(<SourcePushDialog {...source} kind="slack" onClose={() => {}} />);
    const label = "Signing secret (whsec_…)";
    await user.type(await screen.findByLabelText(label, { exact: true }), TYPED);
    await user.click(screen.getByRole("button", { name: "Enable push" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(sentence);
    expect(document.body.textContent).not.toContain(TYPED);
    // Still on the confirm step, with the field empty for the next try.
    expect(screen.getByLabelText(label, { exact: true })).toHaveValue("");
  });
});
