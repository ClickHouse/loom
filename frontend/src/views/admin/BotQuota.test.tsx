import { cleanup, render, screen, waitFor, within } from "../../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { BotQuota } from "../../api";

// A bot's quota cell, which only a platform admin sees, shows the bounds as set, in words for
// an unset one, and sets and clears them.

const api = vi.hoisted(() => ({ listBots: vi.fn(), setBotQuota: vi.fn(), clearBotQuota: vi.fn() }));
vi.mock("../../api", async (orig) => ({ ...(await orig<typeof import("../../api")>()), ...api }));
vi.mock("../../components/ConfirmDialog", () => ({ confirmAction: vi.fn().mockResolvedValue(true) }));
vi.mock("../../components/Toast", async (orig) => ({
  ...(await orig<typeof import("../../components/Toast")>()),
  toast: vi.fn(),
  toastError: vi.fn(),
}));

import { confirmAction } from "../../components/ConfirmDialog";
import { toast, toastError } from "../../components/Toast";
import { ApiError } from "../../lib/errors";
import { axeViolations } from "../../test/axe";
import { BotQuotaCell, botOfSubject, quotaLines, useBotQuotas } from "./BotQuota";

const NONE: BotQuota = { rate_per_s: null, burst: null, daily_requests: 0, daily_cost_usd: 0, own: false };
const SET: BotQuota = { rate_per_s: 2.5, burst: 2.5, daily_requests: 5000, daily_cost_usd: 20, own: true };

beforeEach(() => {
  for (const f of Object.values(api)) f.mockReset();
  vi.mocked(toast).mockReset();
  vi.mocked(toastError).mockReset();
});
afterEach(() => cleanup());

describe("botOfSubject", () => {
  it("names the bot of a bot's own subject only", () => {
    expect(botOfSubject("sa:b1")).toBe("b1");
    expect(botOfSubject("sa:trust:agent")).toBeNull();
    expect(botOfSubject("sa:")).toBeNull();
    expect(botOfSubject("user@example.com")).toBeNull();
  });
});

describe("quotaLines", () => {
  it("words an unset bound as shared rate and no daily cap, never default", () => {
    const lines = quotaLines(NONE);
    expect(lines).toEqual(["shared rate", "no daily cap on requests", "no daily cap on spend"]);
    expect(lines.join(" ")).not.toMatch(/default/);
  });

  it("shows a set rate with the burst it gets, and the daily bounds", () => {
    expect(quotaLines(SET)).toEqual(["2.5 calls a second, burst 2.5", "5,000 requests a day", "$20.00 a day"]);
    expect(quotaLines({ ...SET, rate_per_s: 0.5, burst: 1 })[0]).toBe("0.5 calls a second, burst 1");
    expect(quotaLines({ ...SET, burst: 40 })[0]).toBe("2.5 calls a second, burst 40");
  });
});

describe("BotQuotaCell", () => {
  it("shows the bounds as set with its controls", async () => {
    const { container } = render(<BotQuotaCell org="acme" name="b1" quota={SET} onChanged={vi.fn()} />);
    expect(screen.getByText("5,000 requests a day")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Set… the quota of b1" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Clear the quota of b1" })).toBeInTheDocument();
    expect(await axeViolations(container)).toEqual([]);
  });

  it("sets a quota from the dialog, sending only the bounds entered", async () => {
    api.setBotQuota.mockResolvedValue(undefined);
    const onChanged = vi.fn();
    render(<BotQuotaCell org="acme" name="b1" quota={NONE} onChanged={onChanged} />);
    // No quota of its own: nothing to clear.
    expect(screen.queryByRole("button", { name: /Clear/ })).toBeNull();
    await userEvent.click(screen.getByRole("button", { name: "Set… the quota of b1" }));
    const dialog = await screen.findByRole("dialog", { name: "Quota of b1" });
    const save = within(dialog).getByRole("button", { name: "Save" });
    expect(save).toBeDisabled();
    await userEvent.type(within(dialog).getByLabelText("Daily requests"), "5000");
    await userEvent.type(within(dialog).getByLabelText("Daily spend (USD)"), "20");
    await userEvent.click(save);
    await waitFor(() =>
      expect(api.setBotQuota).toHaveBeenCalledWith("acme", "b1", { daily_requests: 5000, daily_cost_usd: 20 }),
    );
    expect(onChanged).toHaveBeenCalled();
    expect(toast).toHaveBeenCalledWith("Set the quota of b1", "ok");
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it("refuses a burst with no rate and a fractional request count before sending", async () => {
    render(<BotQuotaCell org="acme" name="b1" quota={NONE} onChanged={vi.fn()} />);
    await userEvent.click(screen.getByRole("button", { name: "Set… the quota of b1" }));
    const dialog = await screen.findByRole("dialog", { name: "Quota of b1" });
    await userEvent.type(within(dialog).getByLabelText(/^Burst/), "10");
    expect(within(dialog).getByText("A burst needs a rate.")).toBeInTheDocument();
    await userEvent.type(within(dialog).getByLabelText("Daily requests"), "1.5");
    expect(within(dialog).getByText(/Enter a whole number/)).toBeInTheDocument();
    expect(within(dialog).getByRole("button", { name: "Save" })).toBeDisabled();
    await userEvent.type(within(dialog).getByLabelText("Rate (calls a second)"), "3");
    expect(within(dialog).queryByText("A burst needs a rate.")).toBeNull();
    expect(api.setBotQuota).not.toHaveBeenCalled();
  });

  it("shows the server's refusal in the dialog and keeps it open", async () => {
    api.setBotQuota.mockRejectedValue(
      new ApiError({ status: 404, code: "NOT_FOUND", message: "no bot 'b1' in org 'acme'" }),
    );
    render(<BotQuotaCell org="acme" name="b1" quota={SET} onChanged={vi.fn()} />);
    await userEvent.click(screen.getByRole("button", { name: "Set… the quota of b1" }));
    const dialog = await screen.findByRole("dialog", { name: "Quota of b1" });
    expect(within(dialog).getByLabelText("Rate (calls a second)")).toHaveValue(2.5);
    await userEvent.click(within(dialog).getByRole("button", { name: "Save" }));
    expect(await within(dialog).findByRole("alert")).toHaveTextContent(/no bot 'b1' in org 'acme'/);
    expect(api.setBotQuota).toHaveBeenCalledWith("acme", "b1", {
      rate_per_s: 2.5,
      daily_requests: 5000,
      daily_cost_usd: 20,
    });
  });

  it("leaves a burst at its rate's default blank, so a changed rate takes its own", async () => {
    api.setBotQuota.mockResolvedValue(undefined);
    render(<BotQuotaCell org="acme" name="b1" quota={SET} onChanged={vi.fn()} />);
    await userEvent.click(screen.getByRole("button", { name: "Set… the quota of b1" }));
    const dialog = await screen.findByRole("dialog", { name: "Quota of b1" });
    expect(within(dialog).getByLabelText(/^Burst/)).toHaveValue(null);
    const rate = within(dialog).getByLabelText("Rate (calls a second)");
    await userEvent.clear(rate);
    await userEvent.type(rate, "4");
    await userEvent.click(within(dialog).getByRole("button", { name: "Save" }));
    await waitFor(() =>
      expect(api.setBotQuota).toHaveBeenCalledWith("acme", "b1", {
        rate_per_s: 4,
        daily_requests: 5000,
        daily_cost_usd: 20,
      }),
    );
  });

  it("pre-fills a burst set apart from its rate", async () => {
    render(<BotQuotaCell org="acme" name="b1" quota={{ ...SET, burst: 40 }} onChanged={vi.fn()} />);
    await userEvent.click(screen.getByRole("button", { name: "Set… the quota of b1" }));
    const dialog = await screen.findByRole("dialog", { name: "Quota of b1" });
    expect(within(dialog).getByLabelText(/^Burst/)).toHaveValue(40);
  });

  it("clears a quota of its own after a confirm", async () => {
    api.clearBotQuota.mockResolvedValue(undefined);
    const onChanged = vi.fn();
    render(<BotQuotaCell org="acme" name="b1" quota={SET} onChanged={onChanged} />);
    await userEvent.click(screen.getByRole("button", { name: "Clear the quota of b1" }));
    await waitFor(() => expect(api.clearBotQuota).toHaveBeenCalledWith("acme", "b1"));
    expect(vi.mocked(confirmAction).mock.calls[0]?.[0].title).toBe("Clear the quota of b1?");
    expect(onChanged).toHaveBeenCalled();
  });
});

function Probe({ org, enabled }: { org: string; enabled: boolean }) {
  const { quotas } = useBotQuotas(org, enabled);
  if (quotas === null) return <p>unread</p>;
  if (quotas === "hidden") return <p>hidden</p>;
  return <p>{[...quotas.keys()].join(",")}</p>;
}

describe("useBotQuotas", () => {
  it("reads nothing until enabled, and keeps the org's own bots", async () => {
    api.listBots.mockResolvedValue({
      bots: [
        { name: "b1", org: "acme", quota: SET },
        { name: "b2", org: "beta", quota: NONE },
        { name: "b3", org: "acme" },
      ],
    });
    const { rerender } = render(<Probe org="acme" enabled={false} />);
    expect(screen.getByText("unread")).toBeInTheDocument();
    expect(api.listBots).not.toHaveBeenCalled();
    rerender(<Probe org="acme" enabled />);
    expect(await screen.findByText("b1")).toBeInTheDocument();
  });

  it("hides the quotas of an answer that carries none, or names no bot of the org", async () => {
    api.listBots.mockResolvedValue({ bots: [{ name: "b1", org: "acme" }] });
    const { unmount } = render(<Probe org="acme" enabled />);
    expect(await screen.findByText("hidden")).toBeInTheDocument();
    unmount();
    api.listBots.mockResolvedValue({ bots: [{ name: "b2", org: "beta", quota: SET }] });
    render(<Probe org="acme" enabled />);
    expect(await screen.findByText("hidden")).toBeInTheDocument();
    expect(toastError).not.toHaveBeenCalled();
  });

  it("hides the quotas the server withholds, without a toast", async () => {
    api.listBots.mockRejectedValue(new ApiError({ status: 403, code: "AUTH_INSUFFICIENT", message: "no" }));
    render(<Probe org="acme" enabled />);
    expect(await screen.findByText("hidden")).toBeInTheDocument();
    expect(toastError).not.toHaveBeenCalled();
  });
});
