import { cleanup, render, screen, waitFor, within } from "../../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { AdminBotRow, AdminBotsPage } from "../../api";
import { BOT_SAVE_ENDS_TOKENS, BOT_SAVE_JOURNALLED, KEEPS_CONTEXTS_APART_COST } from "../../lib/labelWords";
import { useStore } from "../../lib/state";
import { renderAsRoles } from "../../test/renderAsRoles";

// Users → Bots → Keeps contexts apart: a platform admin's switch in a bot's detail. A change
// opens a confirm that says what the flag costs and that saving ends the bot's tokens before
// anything is sent. A bot holding what the save cannot send again, its key or a flag or
// setting this build does not know, is left to the CLI.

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
import { KEY_BOT_LINE, UNKNOWN_FLAGS_LINE } from "./BotContexts";

const SWITCH = "Keeps contexts apart";

const bot = (over: Partial<AdminBotRow> = {}, flags: Partial<NonNullable<AdminBotRow["flags"]>> = {}): AdminBotRow => ({
  name: "b1",
  org: "acme",
  active: true,
  namespace_roles: ["team=viewer"],
  key: false,
  issuer: "https://ci.example.com",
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

  it("says the cost and that the tokens end before any call, then saves", async () => {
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
    expect(api.saveBotIsolatesContexts).not.toHaveBeenCalled();

    await userEvent.click(within(dialog).getByRole("button", { name: "Save" }));
    await waitFor(() => expect(api.saveBotIsolatesContexts).toHaveBeenCalledWith(bot(), true));
    await waitFor(() => expect(api.adminListBots).toHaveBeenCalledTimes(2));
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it("turns the flag off", async () => {
    const trusted = bot({}, { isolates_contexts: true });
    api.adminListBots.mockResolvedValue(page([trusted]));
    render(<Bots />);
    const toggle = within(await openDetail()).getByRole("switch", { name: SWITCH });
    expect(toggle).toHaveAttribute("aria-checked", "true");
    await userEvent.click(toggle);

    const dialog = await screen.findByRole("dialog", { name: "Stop keeping contexts apart for b1?" });
    await userEvent.click(within(dialog).getByRole("button", { name: "Save" }));
    await waitFor(() => expect(api.saveBotIsolatesContexts).toHaveBeenCalledWith(trusted, false));
  });

  it("sends nothing on cancel and shows a refused save in the confirm", async () => {
    api.adminListBots.mockResolvedValue(page([bot()]));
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

  // A save without the key would leave the bot none, and one with a pasted key nothing checks
  // could swap it.
  it("is off limits for a bot that signs in with its own key", async () => {
    api.adminListBots.mockResolvedValue(page([bot({ key: true, issuer: "" })]));
    render(<Bots />);
    const toggle = within(await openDetail()).getByRole("switch", { name: SWITCH });
    expect(toggle).toBeDisabled();
    expect(toggle).toHaveAccessibleDescription(KEY_BOT_LINE.replaceAll("`", ""));
  });

  // Turning the flag off clears what the save leaves out: a flag the server cannot read, and
  // a set flag or setting a later release lists that this build does not send.
  it.each([
    ["a flag the server cannot read", bot({}, { unknown: ["later_flag"] })],
    [
      "a flag this build does not send",
      bot({}, { later_narrowing: true } as Partial<NonNullable<AdminBotRow["flags"]>>),
    ],
    ["a setting this build does not send", { ...bot(), later_uris: ["https://ci.example.com/cb"] } as AdminBotRow],
  ])("is off limits for a bot carrying %s", async (_what, carrying) => {
    api.adminListBots.mockResolvedValue(page([carrying]));
    render(<Bots />);
    const toggle = within(await openDetail()).getByRole("switch", { name: SWITCH });
    expect(toggle).toBeDisabled();
    expect(toggle).toHaveAccessibleDescription(UNKNOWN_FLAGS_LINE.replaceAll("`", ""));
  });
});
