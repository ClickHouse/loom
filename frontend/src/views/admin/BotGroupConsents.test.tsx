import { cleanup, render, screen, waitFor, within } from "../../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { GroupConsent, GroupConsentPage } from "../../api/delegation";
import { ApiError } from "../../lib/errors";
import { axeViolations } from "../../test/axe";

// A bot's group consents on Users → Bots: the org admin lists them, adds one for a group's
// id until a day, and revokes one for every member, with the server's refusals shown under
// the field they name.

const api = vi.hoisted(() => ({
  listGroupConsents: vi.fn(),
  setGroupConsent: vi.fn(),
  revokeGroupConsent: vi.fn(),
}));
vi.mock("../../api/delegation", () => api);
const confirmAction = vi.hoisted(() => vi.fn());
vi.mock("../../components/ConfirmDialog", () => ({ confirmAction }));
const toasts = vi.hoisted(() => ({ toast: vi.fn(), toastError: vi.fn() }));
vi.mock("../../components/Toast", async (orig) => ({
  ...(await orig<typeof import("../../components/Toast")>()),
  ...toasts,
}));

import { BotGroupConsents } from "./BotGroupConsents";

const DAY_MS = 86_400_000;
const inDays = (days: number) => new Date(Date.now() + days * DAY_MS).toISOString().slice(0, 10);

const consent = (group: string, over: Partial<GroupConsent> = {}): GroupConsent => ({
  consent_id: `${group}-id`.padEnd(32, "0"),
  bot: "desk",
  group,
  namespaces: ["support"],
  granted_by: "lead@example.com",
  granted_at: "2026-12-01T00:00:00.000Z",
  expires_at: "2027-01-30T00:00:00.000Z",
  ...over,
});

const page = (consents: GroupConsent[], next = ""): GroupConsentPage => ({
  org: "acme",
  consents,
  next_cursor: next,
  max_days: 90,
});

const refusal = (reason: string, message: string) =>
  new ApiError({ status: 422, code: "VALIDATION_ERROR", message, detail: { reason, message } });

beforeEach(() => {
  for (const f of [...Object.values(api), ...Object.values(toasts), confirmAction]) f.mockReset();
  api.listGroupConsents.mockResolvedValue(page([]));
});
afterEach(() => cleanup());

describe("BotGroupConsents", () => {
  it("says what a group consent does when the bot holds none", async () => {
    const { container } = render(<BotGroupConsents org="acme" bot="desk" />);
    expect(
      await screen.findByText("No group consent. Members of a group you add here are read for without approving."),
    ).toBeInTheDocument();
    expect(api.listGroupConsents).toHaveBeenCalledWith({ org: "acme", bot: "desk" }, expect.anything());
    expect(await axeViolations(container)).toEqual([]);
  });

  it("shows a failed read with its request id and reads again on Retry", async () => {
    api.listGroupConsents.mockRejectedValueOnce(
      new ApiError({ status: 503, code: "BACKEND_UNAVAILABLE", message: "away", requestId: "req-9" }),
    );
    render(<BotGroupConsents org="acme" bot="desk" />);
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("Couldn't load the group consents");
    expect(alert).toHaveTextContent("req-9");
    await userEvent.click(within(alert).getByRole("button", { name: "Retry" }));
    await waitFor(() => expect(api.listGroupConsents).toHaveBeenCalledTimes(2));
  });

  it("lists each consent's group, namespaces and admin, and pages on Show more", async () => {
    api.listGroupConsents
      .mockResolvedValueOnce(page([consent("support-team")], "next-1"))
      .mockResolvedValueOnce(page([consent("sales")]));
    const { container } = render(<BotGroupConsents org="acme" bot="desk" />);
    const table = await screen.findByRole("table", { name: "Group consents of desk" });
    expect(within(table).getByText("support-team")).toBeInTheDocument();
    expect(within(table).getByText("lead@example.com")).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Show more" }));
    expect(await within(table).findByText("sales")).toBeInTheDocument();
    expect(api.listGroupConsents).toHaveBeenLastCalledWith({ org: "acme", bot: "desk", cursor: "next-1" });
    expect(screen.queryByRole("button", { name: "Show more" })).toBeNull();
    expect(container.textContent).not.toContain("delegation.");
    expect(await axeViolations(container)).toEqual([]);
  });

  it("adds a consent for the group's id without its prefix and says until when", async () => {
    const day = inDays(30);
    api.setGroupConsent.mockResolvedValue({
      consent: consent("support-team", { expires_at: `${day}T00:00:00.000Z` }),
      created: true,
    });
    const { container } = render(<BotGroupConsents org="acme" bot="desk" />);
    await userEvent.click(await screen.findByRole("button", { name: "Add group consent" }));
    expect(screen.getByText("At most 90 days ahead")).toBeInTheDocument();
    await userEvent.type(screen.getByLabelText("Group id"), "group:support-team");
    await userEvent.type(screen.getByLabelText("Expires (UTC)"), day);
    expect(await axeViolations(container)).toEqual([]);
    await userEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() =>
      expect(api.setGroupConsent).toHaveBeenCalledWith({
        org: "acme",
        bot: "desk",
        group: "support-team",
        expiresAt: `${day}T00:00:00Z`,
      }),
    );
    await waitFor(() =>
      expect(toasts.toast).toHaveBeenCalledWith(
        expect.stringMatching(/^desk reads for members of support-team until /),
        "ok",
      ),
    );
    await waitFor(() => expect(api.listGroupConsents).toHaveBeenCalledTimes(2));
    expect(screen.queryByLabelText("Group id")).toBeNull();
  });

  it("checks the day before sending, and shows the server's refusal under the field it names", async () => {
    render(<BotGroupConsents org="acme" bot="desk" />);
    await userEvent.click(await screen.findByRole("button", { name: "Add group consent" }));
    await userEvent.type(screen.getByLabelText("Group id"), "support-team");
    await userEvent.type(screen.getByLabelText("Expires (UTC)"), inDays(400));
    await userEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(await screen.findByText(/^Pick a day from /)).toBeInTheDocument();
    expect(api.setGroupConsent).not.toHaveBeenCalled();

    api.setGroupConsent.mockRejectedValueOnce(refusal("group_unknown", "no group with members has this id"));
    await userEvent.clear(screen.getByLabelText("Expires (UTC)"));
    await userEvent.type(screen.getByLabelText("Expires (UTC)"), inDays(10));
    await userEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(await screen.findByText("No group with members has this id")).toBeInTheDocument();
    expect(screen.getByLabelText("Group id")).toHaveValue("support-team");
    expect(screen.getByLabelText("Expires (UTC)")).toHaveValue(inDays(10));
    expect(toasts.toastError).not.toHaveBeenCalled();
  });

  it("shows an expiry the server refuses under the day, with the request kept", async () => {
    api.setGroupConsent.mockRejectedValueOnce(
      refusal("expires_at", "expires_at must be after now and at most 90 days ahead"),
    );
    render(<BotGroupConsents org="acme" bot="desk" />);
    await userEvent.click(await screen.findByRole("button", { name: "Add group consent" }));
    await userEvent.type(screen.getByLabelText("Group id"), "support-team");
    await userEvent.type(screen.getByLabelText("Expires (UTC)"), inDays(10));
    await userEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(await screen.findByText(/at most 90 days ahead/)).toBeInTheDocument();
    expect(screen.getByLabelText("Group id")).toHaveValue("support-team");
    expect(screen.getByLabelText("Expires (UTC)")).toHaveValue(inDays(10));
    expect(toasts.toastError).not.toHaveBeenCalled();
  });

  it("says in the form why the server refuses the bot itself", async () => {
    api.setGroupConsent.mockRejectedValueOnce(
      refusal("not_delegation_bot", "this bot is not registered to read as people"),
    );
    render(<BotGroupConsents org="acme" bot="desk" />);
    await userEvent.click(await screen.findByRole("button", { name: "Add group consent" }));
    await userEvent.type(screen.getByLabelText("Group id"), "support-team");
    await userEvent.type(screen.getByLabelText("Expires (UTC)"), inDays(10));
    await userEvent.click(screen.getByRole("button", { name: "Save" }));
    const form = screen.getByRole("form", { name: "Add a group consent of desk" });
    expect(await within(form).findByRole("alert")).toHaveTextContent("not registered to read as people");
    expect(toasts.toastError).not.toHaveBeenCalled();
  });

  it("revokes only after the confirmation and says when it takes effect", async () => {
    api.listGroupConsents.mockResolvedValue(page([consent("support-team")]));
    api.revokeGroupConsent.mockResolvedValue({
      bot: "desk",
      group: "support-team",
      revoked: true,
      effective_within_s: 30,
    });
    render(<BotGroupConsents org="acme" bot="desk" />);
    const revoke = await screen.findByRole("button", { name: "Revoke the group consent of desk for support-team" });
    confirmAction.mockResolvedValueOnce(false);
    await userEvent.click(revoke);
    expect(confirmAction).toHaveBeenCalledWith({
      title: "Stop desk reading for support-team?",
      message: "Its next request for a member of the group is refused.",
      confirmLabel: "Revoke",
      danger: true,
    });
    expect(api.revokeGroupConsent).not.toHaveBeenCalled();
    confirmAction.mockResolvedValueOnce(true);
    await userEvent.click(revoke);
    await waitFor(() =>
      expect(api.revokeGroupConsent).toHaveBeenCalledWith({ org: "acme", bot: "desk", group: "support-team" }),
    );
    await waitFor(() =>
      expect(toasts.toast).toHaveBeenCalledWith(
        "desk no longer reads for support-team; its next request is refused within 30 seconds",
        "ok",
      ),
    );
  });

  it("sends one revoke while the first is in flight", async () => {
    api.listGroupConsents.mockResolvedValue(page([consent("support-team")]));
    let answer: (value: unknown) => void = () => {};
    api.revokeGroupConsent.mockReturnValueOnce(new Promise((resolve) => (answer = resolve)));
    confirmAction.mockResolvedValue(true);
    render(<BotGroupConsents org="acme" bot="desk" />);
    const revoke = await screen.findByRole("button", { name: "Revoke the group consent of desk for support-team" });
    await userEvent.click(revoke);
    await waitFor(() => expect(revoke).toHaveAttribute("aria-busy", "true"));
    await userEvent.click(revoke);
    expect(confirmAction).toHaveBeenCalledTimes(1);
    expect(api.revokeGroupConsent).toHaveBeenCalledTimes(1);
    answer({ bot: "desk", group: "support-team", revoked: true, effective_within_s: 30 });
    await waitFor(() => expect(toasts.toast).toHaveBeenCalledTimes(1));
  });

  it("holds the other rows' Revoke until the running one ends", async () => {
    api.listGroupConsents.mockResolvedValue(page([consent("support-team"), consent("sales")]));
    let answer: (value: unknown) => void = () => {};
    api.revokeGroupConsent.mockReturnValueOnce(new Promise((resolve) => (answer = resolve)));
    confirmAction.mockResolvedValue(true);
    render(<BotGroupConsents org="acme" bot="desk" />);
    const first = await screen.findByRole("button", { name: "Revoke the group consent of desk for support-team" });
    const other = screen.getByRole("button", { name: "Revoke the group consent of desk for sales" });
    await userEvent.click(first);
    await waitFor(() => expect(first).toHaveAttribute("aria-busy", "true"));
    expect(other).toBeDisabled();
    expect(first).not.toBeDisabled();
    answer({ bot: "desk", group: "support-team", revoked: true, effective_within_s: 30 });
    await waitFor(() => expect(other).not.toBeDisabled());
    expect(api.revokeGroupConsent).toHaveBeenCalledTimes(1);
  });
});
