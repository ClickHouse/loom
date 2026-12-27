import { cleanup, render, screen, waitFor, within } from "../../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { AdminBotRow, AdminBotsPage } from "../../api";
import { BOT_SAVE_ENDS_TOKENS, BOT_SAVE_JOURNALLED, KEEPS_CONTEXTS_APART_COST } from "../../lib/labelWords";
import { useStore } from "../../lib/state";
import { renderAsRoles } from "../../test/renderAsRoles";

// Users → Bots → Keeps contexts apart: a platform admin's switch in a bot's detail. A change
// opens a confirm that says what the flag costs and that saving ends the bot's tokens before
// anything is sent; a bot that proves itself with a key is saved with the key pasted again.

const api = vi.hoisted(() => ({ adminListBots: vi.fn(), saveBotIsolatesContexts: vi.fn() }));
vi.mock("../../api", async (orig) => ({ ...(await orig<typeof import("../../api")>()), ...api }));
vi.mock("../../api/delegation", () => ({
  listDelegations: vi.fn(async () => ({ org: "acme", scope: "org", delegations: [], next_cursor: "" })),
  revokeDelegation: vi.fn(),
  listGroupConsents: vi.fn(async () => ({ org: "acme", consents: [], next_cursor: "", max_days: 90 })),
  setGroupConsent: vi.fn(),
  revokeGroupConsent: vi.fn(),
}));
vi.mock("../../components/Toast", async (orig) => ({
  ...(await orig<typeof import("../../components/Toast")>()),
  toast: vi.fn(),
  toastError: vi.fn(),
}));

import { Bots } from "./Bots";
import { UNKNOWN_FLAGS_LINE } from "./BotContexts";

const SWITCH = "Keeps contexts apart";
const PEM = "-----BEGIN PUBLIC KEY-----\nabc\n-----END PUBLIC KEY-----";

const bot = (over: Partial<AdminBotRow> = {}, flags: Partial<NonNullable<AdminBotRow["flags"]>> = {}): AdminBotRow => ({
  name: "b1",
  org: "acme",
  active: true,
  namespace_roles: ["team=viewer"],
  key: true,
  issuer: "",
  flags: {
    read_only: false,
    grants_only: false,
    grants_only_max_role: "writer",
    acting_for: "attribution",
    require_audience: false,
    unknown: [],
    delegation: "none",
    ...flags,
  },
  label: "",
  audience_groups: [],
  reads_as: [],
  reads_as_complete: true,
  quota: { rate_per_s: null, burst: null, daily_requests: 0, daily_cost_usd: 0, own: false },
  use: { requests: 0, cost_usd: 0 },
  ...over,
});

const page = (bots: AdminBotRow[]): AdminBotsPage => ({
  bots,
  bot_flags: "enforced",
  use_window_s: 86_400,
  use_unread: false,
});

function signIn(role: "org_admin" | "platform_admin") {
  useStore.setState({
    identity: { org: "acme", namespace: "team", agent: "loom-ui" },
    whoami: { authenticated: true, subject: "op@example.com", org: "acme", roles: [role], namespaces: [] },
  });
}

async function openDetail(): Promise<HTMLElement> {
  await userEvent.click(await screen.findByRole("button", { name: "Details for b1" }));
  return screen.getByRole("region", { name: "Details of b1" });
}

beforeEach(() => {
  for (const f of Object.values(api)) f.mockReset();
  api.saveBotIsolatesContexts.mockResolvedValue(undefined);
  signIn("platform_admin");
});
afterEach(() => {
  cleanup();
  useStore.setState({ identity: null, whoami: null });
});

describe("Keeps contexts apart", () => {
  it("is a platform admin's switch alone", async () => {
    api.adminListBots.mockResolvedValue(page([bot()]));
    await renderAsRoles(
      () => <Bots />,
      ["org_admin", "platform_admin"],
      async (role, view) => {
        const region = await openDetail();
        const platform = role === "platform_admin";
        expect(within(region).queryAllByRole("switch", { name: SWITCH })).toHaveLength(platform ? 1 : 0);
        expect(view.queryAllByText(KEEPS_CONTEXTS_APART_COST)).toHaveLength(platform ? 1 : 0);
      },
    );
  });

  it("says the cost and that the tokens end before any call, then saves with the pasted key", async () => {
    api.adminListBots.mockResolvedValue(page([bot()]));
    render(<Bots />);
    const region = await openDetail();
    const toggle = within(region).getByRole("switch", { name: SWITCH });
    expect(toggle).toHaveAttribute("aria-checked", "false");
    expect(toggle).toHaveAccessibleDescription(KEEPS_CONTEXTS_APART_COST);
    await userEvent.click(toggle);

    const dialog = await screen.findByRole("dialog", { name: "Keep contexts apart for b1?" });
    for (const line of [KEEPS_CONTEXTS_APART_COST, BOT_SAVE_ENDS_TOKENS, BOT_SAVE_JOURNALLED]) {
      expect(within(dialog).getByText(line)).toBeInTheDocument();
    }
    const save = within(dialog).getByRole("button", { name: "Save" });
    expect(save).toBeDisabled();
    expect(api.saveBotIsolatesContexts).not.toHaveBeenCalled();

    await userEvent.type(within(dialog).getByLabelText("The bot's public key (PEM), as it is registered"), PEM);
    await userEvent.click(save);
    await waitFor(() => expect(api.saveBotIsolatesContexts).toHaveBeenCalledWith(bot(), true, PEM));
    await waitFor(() => expect(api.adminListBots).toHaveBeenCalledTimes(2));
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it("turns the flag off for a bot that proves itself without a key, asking for none", async () => {
    const trusted = bot({ key: false, issuer: "https://ci.example.com" }, { isolates_contexts: true });
    api.adminListBots.mockResolvedValue(page([trusted]));
    render(<Bots />);
    const toggle = within(await openDetail()).getByRole("switch", { name: SWITCH });
    expect(toggle).toHaveAttribute("aria-checked", "true");
    await userEvent.click(toggle);

    const dialog = await screen.findByRole("dialog", { name: "Stop keeping contexts apart for b1?" });
    expect(within(dialog).queryByLabelText(/public key/)).toBeNull();
    await userEvent.click(within(dialog).getByRole("button", { name: "Save" }));
    await waitFor(() => expect(api.saveBotIsolatesContexts).toHaveBeenCalledWith(trusted, false, ""));
  });

  it("sends nothing on cancel and shows a refused save in the confirm", async () => {
    api.adminListBots.mockResolvedValue(page([bot({ key: false, issuer: "https://ci.example.com" })]));
    render(<Bots />);
    const toggle = within(await openDetail()).getByRole("switch", { name: SWITCH });
    await userEvent.click(toggle);
    await userEvent.click(within(await screen.findByRole("dialog")).getByRole("button", { name: "Cancel" }));
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(api.saveBotIsolatesContexts).not.toHaveBeenCalled();

    api.saveBotIsolatesContexts.mockRejectedValueOnce(new Error("refused"));
    await userEvent.click(toggle);
    const dialog = await screen.findByRole("dialog");
    await userEvent.click(within(dialog).getByRole("button", { name: "Save" }));
    expect(await within(dialog).findByRole("alert")).toBeInTheDocument();
    expect(api.adminListBots).toHaveBeenCalledTimes(1);
  });

  it("is off limits for a bot carrying a flag this release does not know", async () => {
    api.adminListBots.mockResolvedValue(page([bot({}, { unknown: ["later_flag"] })]));
    render(<Bots />);
    const toggle = within(await openDetail()).getByRole("switch", { name: SWITCH });
    expect(toggle).toBeDisabled();
    expect(toggle).toHaveAccessibleDescription(UNKNOWN_FLAGS_LINE.replaceAll("`", ""));
  });
});
