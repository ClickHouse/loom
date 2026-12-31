import { act, cleanup, render, screen, waitFor, within } from "../../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { AdminBotRow, AdminBotsPage } from "../../api";
import type { DelegationPage, DelegationRow } from "../../api/delegation";
import { docsUrl } from "../../lib/docsLinks";
import { ApiError } from "../../lib/errors";
import { useStore } from "../../lib/state";
import { axeViolations } from "../../test/axe";

// Users → Bots lists each bot of the reader's view with its ceiling, the server's words for
// its flags and its use, and opens a detail with what it acts as, its audience groups, key,
// quota, what it reads as and delegations (a public client's client ID URL as text, never
// requested). Only a platform admin disables a bot, sets a quota, sees the registration
// command or counts the items of what a bot reads as.

const api = vi.hoisted(() => ({ adminListBots: vi.fn(), adminDisableBot: vi.fn(), previewBotReadsAs: vi.fn() }));
vi.mock("../../api", async (orig) => ({ ...(await orig<typeof import("../../api")>()), ...api }));
const delegations = vi.hoisted(() => ({
  listDelegations: vi.fn(),
  revokeDelegation: vi.fn(),
  listGroupConsents: vi.fn(),
  setGroupConsent: vi.fn(),
  revokeGroupConsent: vi.fn(),
}));
vi.mock("../../api/delegation", () => delegations);
const confirmAction = vi.hoisted(() => vi.fn());
vi.mock("../../components/ConfirmDialog", () => ({ confirmAction }));
vi.mock("../../components/Toast", async (orig) => ({
  ...(await orig<typeof import("../../components/Toast")>()),
  toast: vi.fn(),
  toastError: vi.fn(),
}));

import { Bots } from "./Bots";

const bot = (over: Partial<AdminBotRow> = {}): AdminBotRow => ({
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
  },
  label: "",
  audience_groups: [],
  reads_as: [],
  reads_as_complete: true,
  quota: { rate_per_s: null, burst: null, daily_requests: 0, daily_cost_usd: 0, own: false },
  use: { requests: 0, cost_usd: 0 },
  ...over,
});

const page = (bots: AdminBotRow[], over: Partial<AdminBotsPage> = {}): AdminBotsPage => ({
  bots,
  bot_flags: "enforced",
  use_window_s: 86_400,
  use_unread: false,
  ...over,
});

const consent = (person: string): DelegationRow => ({
  consent_id: `c-${person}`,
  bot: "b1",
  person,
  namespaces: ["team"],
  granted_at: "2026-01-02 10:00:00",
  expires_at: "2026-02-02 10:00:00",
  last_used_at: null,
  renewable: false,
});

const delegationPage = (rows: DelegationRow[], next = ""): DelegationPage => ({
  org: "acme",
  scope: "org",
  delegations: rows,
  next_cursor: next,
  last_use_unread: false,
});

function signIn(role: "org_admin" | "platform_admin" | "writer") {
  useStore.setState({
    identity: { org: "acme", namespace: "team", agent: "loom-ui" },
    whoami: { authenticated: true, subject: "op@example.com", org: "acme", roles: [role], namespaces: [] },
  });
}

const rowOf = (name: string) => within(screen.getByText(name, { selector: "div" }).closest("tr") as HTMLElement);

async function openDetail(name = "b1"): Promise<HTMLElement> {
  await userEvent.click(await screen.findByRole("button", { name: `Details for ${name}` }));
  return screen.getByRole("region", { name: `Details of ${name}` });
}

/** The value of the detail field `label`. */
function field(region: HTMLElement, label: string): HTMLElement {
  const term = within(region).getByText(label, { selector: "dt" });
  return term.nextElementSibling as HTMLElement;
}

beforeEach(() => {
  for (const f of [...Object.values(api), ...Object.values(delegations), confirmAction]) f.mockReset();
  delegations.listDelegations.mockResolvedValue(delegationPage([]));
  delegations.listGroupConsents.mockResolvedValue({ org: "acme", consents: [], next_cursor: "", max_days: 90 });
  signIn("org_admin");
});
afterEach(() => {
  cleanup();
  useStore.setState({ identity: null, whoami: null });
});

describe("Bots rows", () => {
  it("shows five cells and a Details button over a hidden region, read only once opened", async () => {
    api.adminListBots.mockResolvedValue(page([bot()]));
    render(<Bots />);
    const table = await screen.findByRole("table", { name: "Bots" });
    const headers = within(table)
      .getAllByRole("columnheader")
      .map((h) => h.textContent);
    expect(headers.slice(0, 5)).toEqual(["Bot", "Ceiling", "Flags", "Use within your view", "Status"]);
    const row = rowOf("b1");
    expect(row.getByText("team=viewer")).toBeInTheDocument();
    expect(row.getByText("active")).toBeInTheDocument();
    const details = row.getByRole("button", { name: "Details for b1" });
    expect(details).toHaveAttribute("aria-expanded", "false");
    const region = document.getElementById(details.getAttribute("aria-controls") ?? "");
    expect(region).not.toBeNull();
    expect(region).toHaveAttribute("hidden");
    expect(delegations.listDelegations).not.toHaveBeenCalled();

    details.focus();
    await userEvent.keyboard("{Enter}");
    expect(details).toHaveAttribute("aria-expanded", "true");
    expect(region).not.toHaveAttribute("hidden");
    for (const label of ["Acting for", "Audience groups", "Key", "Quota", "Reads as", "Delegations"]) {
      expect(within(region as HTMLElement).getByText(label, { selector: "dt" })).toBeInTheDocument();
    }
    await waitFor(() =>
      expect(delegations.listDelegations).toHaveBeenCalledWith(
        { org: "acme", scope: "org", bot: "b1", person: "" },
        expect.anything(),
      ),
    );
    expect(document.activeElement).toBe(details);
    await userEvent.click(details);
    expect(details).toHaveAttribute("aria-expanded", "false");
  });

  it("shows the server's words for the flags, one line per unknown flag, and a dash for none", async () => {
    const flags = { ...bot().flags!, unknown: ["x"] };
    api.adminListBots.mockResolvedValue(
      page([bot({ label: "grants only (max viewer), requires an audience", flags }), bot({ name: "b2" })]),
    );
    render(<Bots />);
    await screen.findByRole("table", { name: "Bots" });
    const row = rowOf("b1");
    expect(row.getByText("grants only (max viewer), requires an audience")).toBeInTheDocument();
    expect(row.getAllByText(/^unknown flag:/).map((e) => e.textContent)).toEqual(["unknown flag: x"]);
    expect(rowOf("b2").getAllByRole("cell")[2]).toHaveTextContent("–");
  });

  it("shows a read-only bot's companion writer and derivation flags in the server's words", async () => {
    const flags = { ...bot().flags!, read_only: true, companion_writer: "writer", declares_derivation: true };
    api.adminListBots.mockResolvedValue(
      page([bot({ label: "read-only, writes through writer, declares derivation", flags })]),
    );
    render(<Bots />);
    await screen.findByRole("table", { name: "Bots" });
    expect(rowOf("b1").getAllByRole("cell")[2]).toHaveTextContent(
      "read-only, writes through writer, declares derivation",
    );
  });

  it("words the use within the reader's view, an unread ledger and an answer without a window", async () => {
    api.adminListBots.mockResolvedValueOnce(page([bot({ use: { requests: 2, cost_usd: 0.5 } })]));
    const { unmount } = render(<Bots />);
    expect(await screen.findByText("2 requests and $0.50 in the last 24 hours")).toBeInTheDocument();
    unmount();
    api.adminListBots.mockResolvedValueOnce(page([bot({ use: null })], { use_unread: true }));
    const second = render(<Bots />);
    expect(await screen.findByText("use could not be read")).toBeInTheDocument();
    second.unmount();
    api.adminListBots.mockResolvedValueOnce({ bots: [bot({ use: undefined })] });
    render(<Bots />);
    await screen.findByRole("table", { name: "Bots" });
    expect(rowOf("b1").getAllByRole("cell")[3]).toHaveTextContent("–");
  });

  it("labels a bot that answered unmapped people, with its tip and the docs section, and no other", async () => {
    api.adminListBots.mockResolvedValue(
      page([
        bot({ answers_unmapped: true }),
        bot({ name: "b2", answers_unmapped: false }),
        bot({ name: "b3", answers_unmapped: null }),
        bot({ name: "b4", answers_unmapped: undefined }),
      ]),
    );
    render(<Bots />);
    await screen.findByRole("table", { name: "Bots" });
    expect(screen.getAllByText("Answers unmapped people")).toHaveLength(1);
    const label = rowOf("b1").getByText("Answers unmapped people");
    act(() => label.closest<HTMLElement>("[role='note']")?.focus());
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "Answers people it could not match to a Loom account, under its own access.",
    );
    const link = rowOf("b1").getByRole("link", { name: /How the chat app answers unmapped people/ });
    expect(link).toHaveAttribute("href", docsUrl("architecture/security.md", "chat-app-identity"));
    expect(link.getAttribute("href")).toMatch(/\/architecture\/security#chat-app-identity$/);
    for (const name of ["b2", "b3", "b4"]) {
      expect(rowOf(name).queryByRole("link", { name: /unmapped/ })).toBeNull();
    }
  });

  it("has no accessibility violations with a detail open", async () => {
    signIn("platform_admin");
    api.adminListBots.mockResolvedValue(page([bot({ answers_unmapped: true }), bot({ name: "b2", active: false })]));
    const { container } = render(<Bots />);
    const region = await openDetail();
    await within(region).findByText("No delegation of b1");
    expect(await axeViolations(container)).toEqual([]);
  });

  it("names the org of each bot to a platform admin alone", async () => {
    signIn("platform_admin");
    api.adminListBots.mockResolvedValue(page([bot({ org: "beta" })]));
    render(<Bots />);
    await screen.findByRole("table", { name: "Bots" });
    expect(rowOf("b1").getByText("beta")).toBeInTheDocument();
  });
});

describe("Bots detail", () => {
  it("lists the audience groups, none, or a dash for an answer without them", async () => {
    api.adminListBots.mockResolvedValue(
      page([
        bot({ audience_groups: ["group:eng"] }),
        bot({ name: "b2", audience_groups: [] }),
        bot({ name: "b3", audience_groups: undefined }),
      ]),
    );
    render(<Bots />);
    expect(field(await openDetail("b1"), "Audience groups")).toHaveTextContent("group:eng");
    expect(field(await openDetail("b2"), "Audience groups")).toHaveTextContent(/^none$/);
    expect(field(await openDetail("b3"), "Audience groups")).toHaveTextContent(/^–$/);
  });

  it("reads Key, the issuer, or No key", async () => {
    api.adminListBots.mockResolvedValue(
      page([
        bot(),
        bot({ name: "b2", key: false, issuer: "https://ci.example" }),
        bot({ name: "b3", key: false, issuer: "" }),
      ]),
    );
    render(<Bots />);
    expect(field(await openDetail("b1"), "Key")).toHaveTextContent(/^Key$/);
    expect(field(await openDetail("b2"), "Key")).toHaveTextContent("Issuer https://ci.example");
    expect(field(await openDetail("b3"), "Key")).toHaveTextContent("No key");
  });

  it("marks a public client, reads No key and shows its client ID URL as text it never requests", async () => {
    const url = "https://app.example.com/client.json";
    const fetchSpy = vi.spyOn(globalThis, "fetch");
    api.adminListBots.mockResolvedValue(
      page([bot({ key: false, public_client: true, client_id_url: url }), bot({ name: "b2" })]),
    );
    render(<Bots />);
    await screen.findByRole("table", { name: "Bots" });
    expect(rowOf("b1").getByText("Public client")).toBeInTheDocument();
    expect(rowOf("b2").queryByText("Public client")).toBeNull();
    const region = await openDetail("b1");
    expect(field(region, "Key")).toHaveTextContent("No key");
    const shown = field(region, "Client ID URL");
    expect(shown).toHaveTextContent(url);
    expect(within(shown).queryByRole("link")).toBeNull();
    // Beside the URL in its row: an absolutely placed button would leave the row.
    expect(within(shown).getByRole("button", { name: "Copy the client ID URL of b1" })).not.toHaveClass("absolute");
    expect(within(await openDetail("b2")).queryByText("Client ID URL", { selector: "dt" })).toBeNull();
    const requested = fetchSpy.mock.calls.map(([input]) => String(input instanceof Request ? input.url : input));
    expect(requested.filter((u) => u.includes("app.example.com"))).toEqual([]);
    fetchSpy.mockRestore();
  });

  it("reads attribution for a row without flags, and offers no change to it", async () => {
    api.adminListBots.mockResolvedValue(page([bot({ flags: undefined })]));
    render(<Bots />);
    const acting = field(await openDetail(), "Acting for");
    expect(acting).toHaveTextContent(/^attribution$/);
    expect(within(acting).queryByRole("button")).toBeNull();
  });

  it("lists each label with its sources, one mapped on none, and a cut list", async () => {
    api.adminListBots.mockResolvedValue(
      page([
        bot({
          reads_as: [
            { label: "support", sources: [{ namespace: "team", name: "handbook" }] },
            { label: "ops", sources: [] },
          ],
          reads_as_complete: false,
        }),
      ]),
    );
    render(<Bots />);
    const mappings = field(await openDetail(), "Reads as");
    expect(mappings).toHaveTextContent("support: team/handbook");
    expect(mappings).toHaveTextContent("ops: mapped on no source");
    expect(within(mappings).getByText("more mappings than this page shows")).toBeInTheDocument();
    expect(within(mappings).queryByRole("button", { name: "Count items" })).toBeNull();
    expect(api.previewBotReadsAs).not.toHaveBeenCalled();
  });

  it("counts on a platform admin's request the items each principal of each mapping admits, as the dry run does", async () => {
    signIn("platform_admin");
    api.adminListBots.mockResolvedValue(
      page([
        bot({
          reads_as: [
            { label: "support", sources: [{ namespace: "team", name: "handbook" }] },
            { label: "ops", sources: [] },
          ],
        }),
      ]),
    );
    api.previewBotReadsAs.mockResolvedValue({
      reads_as: [
        {
          label: "support",
          sources: [
            {
              namespace: "team",
              name: "handbook",
              targets: [
                { target: "group:support", items: 12 },
                { target: "group:escalations", items: 1 },
                { target: "user:ann@example.com", items: 0, refused: "reads_as_person" },
                { target: "user:desk@example.com", items: 0, refused: "unchecked" },
              ],
            },
            { namespace: "archive", name: "drive", targets: [{ target: "group:support", items: null }] },
          ],
        },
        { label: "ops", sources: [] },
      ],
      reads_as_complete: true,
    });
    render(<Bots />);
    const reads = field(await openDetail(), "Reads as");
    // The list opens without a count: the counts read the mirrors, so they wait for a press.
    expect(reads).toHaveTextContent("support: team/handbook");
    expect(api.previewBotReadsAs).not.toHaveBeenCalled();
    await userEvent.click(within(reads).getByRole("button", { name: "Count items" }));
    expect(await within(reads).findByText(/group:support \(12 items\)/)).toBeInTheDocument();
    expect(reads).toHaveTextContent("group:escalations (1 item),");
    expect(reads).toHaveTextContent("user:ann@example.com (a person: admits nothing)");
    // A lookup that failed admits nothing too, but is not called a person.
    expect(reads).toHaveTextContent("user:desk@example.com (couldn't be checked: admits nothing for now)");
    expect(reads).toHaveTextContent("archive/drive: group:support (not counted: past what one dry run reads)");
    expect(reads).toHaveTextContent("ops: mapped on no source");
    expect(api.previewBotReadsAs).toHaveBeenCalledWith({ org: "acme", name: "b1", labels: ["support", "ops"] });
  });

  it("keeps the list and offers the count again when the counts cannot be read", async () => {
    signIn("platform_admin");
    api.adminListBots.mockResolvedValue(
      page([bot({ reads_as: [{ label: "support", sources: [{ namespace: "team", name: "handbook" }] }] })]),
    );
    api.previewBotReadsAs.mockRejectedValueOnce(
      new ApiError({ status: 503, code: "BACKEND_UNAVAILABLE", message: "down", requestId: "req-c1" }),
    );
    api.previewBotReadsAs.mockResolvedValue({
      reads_as: [
        {
          label: "support",
          sources: [{ namespace: "team", name: "handbook", targets: [{ target: "group:support", items: 3 }] }],
        },
      ],
      reads_as_complete: false,
    });
    render(<Bots />);
    const reads = field(await openDetail(), "Reads as");
    await userEvent.click(within(reads).getByRole("button", { name: "Count items" }));
    // The line's own lead-in, then the server's words and the request id: no second lead-in.
    expect((await within(reads).findByRole("alert")).textContent).toBe(
      "Couldn't count what b1 reads as: down. Request id req-c1.",
    );
    // A server a release behind, or one that cannot count, still shows what maps the labels.
    expect(reads).toHaveTextContent("support: team/handbook");
    await userEvent.click(within(reads).getByRole("button", { name: "Count items" }));
    expect(await within(reads).findByText(/group:support \(3 items\)/)).toBeInTheDocument();
    expect(within(reads).getByText("more mappings than this page shows")).toBeInTheDocument();
  });

  it("shows an org admin a read-only quota and no Disable", async () => {
    api.adminListBots.mockResolvedValue(page([bot()]));
    render(<Bots />);
    const quota = field(await openDetail(), "Quota");
    expect(within(quota).getByText("shared rate")).toBeInTheDocument();
    expect(within(quota).queryByRole("button")).toBeNull();
    expect(screen.queryByRole("button", { name: "Disable b1" })).toBeNull();
    expect(screen.queryByText(/loom bot create/)).toBeNull();
  });
});

describe("Bots for a platform admin", () => {
  beforeEach(() => signIn("platform_admin"));

  it("disables a bot only after the confirm, then reads the list again", async () => {
    api.adminListBots.mockResolvedValue(page([bot()]));
    api.adminDisableBot.mockResolvedValue({ disabled: true });
    render(<Bots />);
    const disable = await screen.findByRole("button", { name: "Disable b1" });
    confirmAction.mockResolvedValueOnce(false);
    await userEvent.click(disable);
    expect(confirmAction).toHaveBeenCalledWith({
      title: "Disable bot b1?",
      message: "Its tokens are revoked, its next request is refused, and its key leaves the credential lists.",
      confirmLabel: "Disable",
      danger: true,
    });
    expect(api.adminDisableBot).not.toHaveBeenCalled();
    confirmAction.mockResolvedValueOnce(true);
    await userEvent.click(disable);
    await waitFor(() => expect(api.adminDisableBot).toHaveBeenCalledWith({ name: "b1" }));
    await waitFor(() => expect(api.adminListBots).toHaveBeenCalledTimes(2));
  });

  it("offers the narrowing flags in the command only once every replica enforces them", async () => {
    for (const bot_flags of [undefined, "pending" as const]) {
      api.adminListBots.mockResolvedValueOnce(page([bot()], { bot_flags }));
      const { unmount } = render(<Bots />);
      const command = await screen.findByText(/loom bot create --name <name> --org <org>/);
      for (const flag of ["--read-only", "--grants-only", "--acting-for"]) {
        expect(command.textContent).not.toContain(flag);
      }
      unmount();
    }
    api.adminListBots.mockResolvedValueOnce(page([bot()]));
    render(<Bots />);
    const command = await screen.findByText(/loom bot create/);
    expect(command.textContent).toContain("--read-only");
    expect(command.textContent).toContain("--grants-only viewer");
    expect(command.textContent).toContain("--acting-for strict");
  });

  it("sets the quota from the detail", async () => {
    api.adminListBots.mockResolvedValue(page([bot()]));
    render(<Bots />);
    const quota = field(await openDetail(), "Quota");
    expect(within(quota).getByRole("button", { name: "Set… the quota of b1" })).toBeInTheDocument();
  });
});

describe("Bots delegations", () => {
  it("shows more after the first page, and finds a person from the first page", async () => {
    api.adminListBots.mockResolvedValue(page([bot()]));
    delegations.listDelegations
      .mockResolvedValueOnce(delegationPage([consent("ada@example.com")], "next-1"))
      .mockResolvedValueOnce(delegationPage([consent("bob@example.com")]))
      .mockResolvedValueOnce(delegationPage([]));
    render(<Bots />);
    const region = await openDetail();
    expect(await within(region).findByText("ada@example.com")).toBeInTheDocument();
    await userEvent.click(within(region).getByRole("button", { name: "Show more" }));
    expect(await within(region).findByText("bob@example.com")).toBeInTheDocument();
    expect(within(region).getByText("ada@example.com")).toBeInTheDocument();
    expect(delegations.listDelegations).toHaveBeenLastCalledWith({
      org: "acme",
      scope: "org",
      bot: "b1",
      person: "",
      cursor: "next-1",
    });
    expect(within(region).queryByRole("button", { name: "Show more" })).toBeNull();

    await userEvent.type(within(region).getByLabelText("Person"), "cy@example.com");
    await userEvent.click(within(region).getByRole("button", { name: "Find" }));
    expect(await within(region).findByText("No delegation of b1 for this person")).toBeInTheDocument();
    expect(delegations.listDelegations).toHaveBeenLastCalledWith(
      { org: "acme", scope: "org", bot: "b1", person: "cy@example.com" },
      expect.anything(),
    );
  });

  it("shows the group consents of a bot that reads as people, and of no other", async () => {
    const flags = { ...bot().flags!, delegation: "consented" };
    api.adminListBots.mockResolvedValue(page([bot({ flags })]));
    render(<Bots />);
    const region = await openDetail();
    expect(within(region).getByText("Group consent", { selector: "dt" })).toBeInTheDocument();
    expect(
      await within(region).findByText(
        "No group consent. Members of a group you add here are read for without approving.",
      ),
    ).toBeInTheDocument();
    expect(delegations.listGroupConsents).toHaveBeenCalledWith({ org: "acme", bot: "b1" }, expect.anything());
    cleanup();
    delegations.listGroupConsents.mockClear();
    api.adminListBots.mockResolvedValue(page([bot()]));
    render(<Bots />);
    const plain = await openDetail();
    expect(within(plain).queryByText("Group consent", { selector: "dt" })).toBeNull();
    expect(delegations.listGroupConsents).not.toHaveBeenCalled();
  });

  // Fails when the failed read's line carries a second lead-in or no request id, or Retry
  // does not read the list again.
  it("words a failed read of the delegations after its own lead-in, and reads again on Retry", async () => {
    api.adminListBots.mockResolvedValue(page([bot()]));
    delegations.listDelegations
      .mockRejectedValueOnce(
        new ApiError({ status: 503, code: "BACKEND_UNAVAILABLE", message: "down", requestId: "req-d1" }),
      )
      .mockResolvedValue(delegationPage([consent("ada@example.com")]));
    render(<Bots />);
    const region = await openDetail();
    const alert = await within(region).findByRole("alert");
    expect(within(alert).getByText(/^Couldn't load the delegations:/).textContent).toBe(
      "Couldn't load the delegations: down. Request id req-d1.",
    );
    await userEvent.click(within(alert).getByRole("button", { name: "Retry" }));
    expect(await within(region).findByText("ada@example.com")).toBeInTheDocument();
    expect(within(region).queryByRole("alert")).toBeNull();
    expect(delegations.listDelegations).toHaveBeenCalledTimes(2);
  });

  it("says when the bot holds no delegation", async () => {
    api.adminListBots.mockResolvedValue(page([bot()]));
    render(<Bots />);
    const region = await openDetail();
    expect(await within(region).findByText("No delegation of b1")).toBeInTheDocument();
  });

  it("revokes only after the confirm, then reads the first page again", async () => {
    api.adminListBots.mockResolvedValue(page([bot()]));
    delegations.listDelegations.mockResolvedValue(delegationPage([consent("ada@example.com")]));
    delegations.revokeDelegation.mockResolvedValue({ consent_id: "c-ada", revoked: true, effective_within_s: 30 });
    render(<Bots />);
    const region = await openDetail();
    const revoke = await within(region).findByRole("button", {
      name: "Revoke the delegation of b1 from ada@example.com",
    });
    confirmAction.mockResolvedValueOnce(false);
    await userEvent.click(revoke);
    expect(confirmAction).toHaveBeenCalledWith({
      title: "Revoke this delegation?",
      message: "The bot's next request with it is refused.",
      confirmLabel: "Revoke",
      danger: true,
    });
    expect(delegations.revokeDelegation).not.toHaveBeenCalled();
    confirmAction.mockResolvedValueOnce(true);
    await userEvent.click(revoke);
    await waitFor(() =>
      expect(delegations.revokeDelegation).toHaveBeenCalledWith({ org: "acme", consentId: "c-ada@example.com" }),
    );
    await waitFor(() => expect(delegations.listDelegations).toHaveBeenCalledTimes(2));
  });
});

describe("Bots states", () => {
  const refused = (message: string) => new ApiError({ status: 403, code: "AUTH_INSUFFICIENT", message });
  // A replica a release behind serves the listing to platform admins alone.
  const platformOnly = "this admin endpoint requires the PLATFORM_ADMIN role";

  it("tells an org admin refused by a replica a release behind when bots are listed", async () => {
    api.adminListBots.mockRejectedValue(refused(platformOnly));
    render(<Bots />);
    expect(
      await screen.findByText("Bots are listed for org admins once every replica runs this release."),
    ).toBeInTheDocument();
  });

  it("gives an org admin its own org's refusal in the server's words", async () => {
    const own = "cannot list the bots of org 'acme': the subject this token acts for is refused there";
    api.adminListBots.mockRejectedValue(refused(own));
    render(<Bots />);
    expect(await screen.findByText(/the subject this token acts for is refused there/)).toBeInTheDocument();
    expect(screen.queryByText(/once every replica runs this release/)).toBeNull();
  });

  it("tells any other refused reader who sees bots", async () => {
    signIn("writer");
    api.adminListBots.mockRejectedValue(refused(platformOnly));
    render(<Bots />);
    expect(await screen.findByText("Only org and platform admins see bots.")).toBeInTheDocument();
  });

  it("says no bot is registered in the org to an org admin, and none at all to a platform admin", async () => {
    api.adminListBots.mockResolvedValue(page([]));
    const { unmount } = render(<Bots />);
    expect(await screen.findByText("No bots are registered in this org.")).toBeInTheDocument();
    unmount();
    signIn("platform_admin");
    render(<Bots />);
    expect(await screen.findByText("No bots are registered.")).toBeInTheDocument();
  });
});
