import { act, cleanup, fireEvent, render, screen, waitFor, within } from "../../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  getMemoryById,
  listRunsPage,
  type MemoryById,
  type MyNamespaceEntry,
  type RunRow,
  type WhoAmI,
} from "../../api";
import {
  curatorStatus,
  type CuratorDraft,
  type CuratorFinding,
  type CuratorLastPass,
  type CuratorSetup,
  type CuratorStatus,
  type CuratorStewardship,
} from "../../api/curator";
import { ApiError } from "../../lib/errors";
import { resetNamespaceRoleCache } from "../../lib/namespaceRole";
import { useStore } from "../../lib/state";
import { STATE_LABEL } from "../../lib/stewardship";
import { axeViolations } from "../../test/axe";
import { must } from "../../test/must";
import { generatedOpsText } from "../../test/opNames";
import { CuratorPanel } from "./Curator";

vi.mock("../../api/curator", () => ({ curatorStatus: vi.fn() }));
// The read by id that names the identity holding a finding's fact, and the run list a role
// below admin is shown the newest pass from.
vi.mock("../../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api")>()),
  getMemoryById: vi.fn(),
  listRunsPage: vi.fn(),
}));

const person: WhoAmI = {
  authenticated: true,
  subject: "o@example.com",
  org: "acme",
  roles: ["USER"],
  namespaces: ["team"],
};

const member = (role: MyNamespaceEntry["role"]): MyNamespaceEntry => ({
  namespace: "team",
  role,
  status: "active",
  visibility: "private",
  description: "",
  joined_at: null,
  is_new: false,
});

/** The signed-in person's role on the namespace the panel reads. */
function seed(role: MyNamespaceEntry["role"]) {
  act(() => {
    useStore.setState({
      identity: { org: "acme", namespace: "team", agent: "loom-ui" },
      whoami: person,
      myNamespaces: [member(role)],
      inspectedMemoryKey: null,
    });
  });
}

const finding = (key: string, code: string, title: string, over: Partial<CuratorFinding> = {}): CuratorFinding => ({
  memory_id: `id-${key}`,
  memory_key: key,
  code,
  title,
  count: 0,
  ref: "",
  ...over,
});

/** The row a read by id answers: the fact, and the identity that holds it under its key. */
const held = (id: string, key: string, over: Partial<MemoryById> = {}): MemoryById => ({
  found: true,
  memory_id: id,
  namespace: "team",
  memory_key: key,
  value: null,
  version: 1,
  pinned: false,
  created_at: null,
  agent: "support",
  user_id: "-",
  session_id: "-",
  ...over,
});

const PIN_TITLE =
  "Served on 3 or more of the last 7 days, or to 3 or more readers in them; a pin stamps the fact with the person who pins it";
const BREADTH_UNREAD = {
  code: "breadth_unread",
  title: "Facts read by many readers are not listed: the read record could not be counted",
};
/** A pin candidate as the server lists it. */
const candidate = (key: string, over: Partial<CuratorFinding>) => finding(key, "served_often", PIN_TITLE, over);

/** Every section, as a server on this build answers an admin. One finding carries a code
 *  and a title this build has no words for. */
const FULL: CuratorStatus = {
  proposals: { pending: 3, oldest_days: 12, filed_7d: 5, decided_7d: 2, unavailable: "" },
  flagged: {
    items: [
      finding("refund-window", "harm_reported", "Reported harmful", { count: 4 }),
      finding("sla-hours", "escalated_twice", "Escalated by two reviewers", { count: 2 }),
    ],
    unavailable: "",
  },
  stale: {
    items: [
      finding("upload-backoff", "stale_link", "Linked code changed", { ref: "src/uploads/retry.py::retry_upload" }),
    ],
    unavailable: "",
  },
  primer: {
    guide_tokens: 120,
    guide_budget_tokens: 200,
    pinned: 3,
    pinned_tokens: 620,
    pinned_budget_tokens: 500,
    over: true,
    unavailable: "",
  },
  pin: { items: [finding("deploy-checklist", "served_often", PIN_TITLE, { count: 5 })], unavailable: "" },
  unpin: {
    items: [finding("spring-sale-banner", "unused_pin", "Pinned, with no use labelled in 30 days")],
    unavailable: "",
  },
};

const CARDS = ["Proposals", "Needs a second look", "Out of date", "Startup budget", "Worth pinning", "Pins to remove"];

beforeEach(() => {
  window.history.replaceState(null, "", "/admin/review_queue?tab=curator");
  resetNamespaceRoleCache();
  // A test that opens a finding says what the read by id answers.
  vi.mocked(getMemoryById).mockReset();
  // No pass has run unless a test says so.
  vi.mocked(listRunsPage).mockReset();
  vi.mocked(listRunsPage).mockResolvedValue({ runs: [], total: 0, paged: true });
});
afterEach(() => {
  cleanup();
  vi.clearAllMocks();
  useStore.setState({
    whoami: null,
    myNamespaces: null,
    inspectedMemoryKey: null,
    inspectedAgent: "",
    inspectedOwner: null,
  });
});

/** Renders the panel for an admin over `status`, as its read on open answers it. */
async function show(status: CuratorStatus) {
  vi.mocked(curatorStatus).mockResolvedValueOnce(status);
  seed("admin");
  const view = render(<CuratorPanel />);
  await waitFor(() => expect(curatorStatus).toHaveBeenCalledTimes(1));
  await waitFor(() => expect(screen.queryByRole("status")).toBeNull());
  return view;
}

const card = (title: string) => screen.getByRole("region", { name: title });
const cards = () => screen.queryAllByRole("heading", { level: 2 }).map((h) => h.textContent);
/** The row of the finding whose key opens `key`. */
const rowOf = (title: string, key: string) =>
  must(within(card(title)).getByRole("button", { name: key }).closest("tr"), `the row of ${key}`);

describe("CuratorPanel", () => {
  it("shows one card per section with the server's titles", async () => {
    const { container } = await show(FULL);
    // One call, for every section of the namespace on screen.
    expect(vi.mocked(curatorStatus).mock.calls[0][0]).toEqual({ org: "acme", namespace: "team" });
    expect(cards()).toEqual(CARDS);
    // No list is as long as the tab asked for, so none says it is cut.
    expect(screen.queryByText(/are listed/)).toBeNull();

    const proposals = within(card("Proposals"));
    for (const [label, value] of [
      ["Pending", "3"],
      ["Oldest waiting", "12 days"],
      ["Filed in 7 days", "5"],
      ["Decided in 7 days", "2"],
    ])
      expect(must(proposals.getByText(label).parentElement, label)).toHaveTextContent(value);

    // Each finding says why in the words the server sent, a code this build does not
    // know included, with its key and its count.
    expect(within(rowOf("Needs a second look", "refund-window")).getByText("Reported harmful")).toBeInTheDocument();
    expect(within(rowOf("Needs a second look", "refund-window")).getByText("4")).toBeInTheDocument();
    expect(within(rowOf("Needs a second look", "sla-hours")).getByText("Escalated by two reviewers")).toBeVisible();
    const stale = rowOf("Out of date", "upload-backoff");
    expect(within(stale).getByText("Linked code changed")).toBeInTheDocument();
    expect(within(stale).getByText("src/uploads/retry.py::retry_upload")).toBeInTheDocument();
    expect(within(rowOf("Worth pinning", "deploy-checklist")).getByText(PIN_TITLE)).toBeInTheDocument();
    expect(within(rowOf("Worth pinning", "deploy-checklist")).getByText("5")).toBeInTheDocument();
    expect(
      within(rowOf("Pins to remove", "spring-sale-banner")).getByText("Pinned, with no use labelled in 30 days"),
    ).toBeInTheDocument();

    // The guide and the pinned facts, each against its budget.
    const budget = within(card("Startup budget"));
    expect(budget.getByRole("meter", { name: "Guide" })).toHaveAttribute("aria-valuetext", "120 of 200 tokens");
    expect(budget.getByRole("meter", { name: "Pinned facts" })).toHaveAttribute(
      "aria-valuetext",
      "3 facts, 620 of 500 tokens",
    );
    expect(budget.getByText("Over budget")).toBeInTheDocument();
    expect(await axeViolations(container)).toEqual([]);
  });

  it("asks for no findings below admin and shows the shared role line", async () => {
    seed("writer");
    const { container } = render(<CuratorPanel />);
    expect(await screen.findByText("Needs admin on team. An admin of it can grant that.")).toBeVisible();
    // No pass has run: the line is the whole tab, with no card, no error and no sentence of
    // the tab's own.
    await waitFor(() => expect(listRunsPage).toHaveBeenCalledTimes(1));
    expect(container).toHaveTextContent(/^Needs admin on team\. An admin of it can grant that\.$/);
    expect(cards()).toEqual([]);
    expect(screen.queryByRole("alert")).toBeNull();
    expect(curatorStatus).not.toHaveBeenCalled();
  });

  it("says why a section is unavailable", async () => {
    await show({
      ...FULL,
      flagged: { items: [], unavailable: "too_large" },
      stale: { items: [], unavailable: "" },
      primer: { ...must(FULL.primer, "the primer"), pinned: 0, pinned_tokens: 0, unavailable: "too_large" },
      unpin: { items: [], unavailable: "no_usage_labels" },
    });
    const flagged = within(card("Needs a second look"));
    expect(flagged.getByText("Too many rows to list here")).toBeInTheDocument();
    expect(flagged.queryByRole("table")).toBeNull();
    expect(flagged.queryByText("Nothing to do")).toBeNull();
    const unpin = within(card("Pins to remove"));
    expect(unpin.getByText("No usage labels in this namespace yet")).toBeInTheDocument();
    expect(unpin.queryByText("Nothing to do")).toBeNull();
    // The guide is measured; the pinned facts say why they are not.
    const budget = within(card("Startup budget"));
    expect(budget.getAllByRole("meter")).toHaveLength(1);
    // The card lists no row, so its words name what was not measured.
    expect(budget.getByText("Too many pinned facts to measure")).toBeInTheDocument();
    expect(budget.queryByText("Too many rows to list here")).toBeNull();
    // A section that was computed and lists nothing says so.
    expect(within(card("Out of date")).getByText("Nothing to do")).toBeInTheDocument();
    expect(cards()).toEqual(CARDS);
  });

  it("lists a fact whose cited document is gone", async () => {
    // Fails when the card drops either title or the document, a row does not open its
    // fact, or the rule that lists such a fact is missing.
    const stale = {
      items: [
        finding("refund-window", "source_changed", "Source document changed", { ref: "document:kb://refunds.md" }),
        finding("returns-label", "source_gone", "Source document gone", { ref: "document:kb://returns.md" }),
      ],
      unavailable: "",
      citing_unavailable: "",
    };
    vi.mocked(getMemoryById).mockResolvedValue(held("id-returns-label", "returns-label"));
    await show({ ...FULL, stale });
    const changed = rowOf("Out of date", "refund-window");
    expect(within(changed).getByText("Source document changed")).toBeInTheDocument();
    expect(within(changed).getByText("document:kb://refunds.md")).toBeInTheDocument();
    const gone = rowOf("Out of date", "returns-label");
    expect(within(gone).getByText("Source document gone")).toBeInTheDocument();
    expect(within(gone).getByText("document:kb://returns.md")).toBeInTheDocument();
    const out = within(card("Out of date"));
    expect(
      out.getByText(
        "A fact that cites a document is listed when the document's title or text changes or the document is deleted. Saving the fact's text takes it off the list.",
      ),
    ).toBeInTheDocument();
    expect(out.queryByText(/are not shown/)).toBeNull();
    // The rule belongs to this card alone.
    expect(within(card("Needs a second look")).queryByText(/cites a document/)).toBeNull();
    // The row opens its fact, as every finding does.
    await userEvent.click(out.getByRole("button", { name: "returns-label" }));
    await waitFor(() => expect(useStore.getState().inspectedMemoryKey).toBe("returns-label"));
    expect(vi.mocked(getMemoryById).mock.calls[0]?.slice(0, 2)).toEqual(["acme", "id-returns-label"]);
  });

  it("says when the citing facts were not read", async () => {
    // Fails when a list that leaves out the facts citing a document reads as the whole
    // list, or drops the facts it does hold.
    const kept = must(FULL.stale, "the stale section").items;
    const said: Record<string, string> = {
      too_large:
        "More facts cite a document than this list reads, so facts whose cited document changed or was deleted are not shown.",
      unavailable:
        "The cited documents could not be read, so facts whose cited document changed or was deleted are not shown.",
      // A code a later server sends still says those facts are missing.
      paused: "Facts whose cited document changed or was deleted are not shown.",
    };
    for (const [code, words] of Object.entries(said)) {
      const view = await show({ ...FULL, stale: { items: kept, unavailable: "", citing_unavailable: code } });
      const out = within(card("Out of date"));
      expect(out.getByText(words)).toBeInTheDocument();
      expect(out.getByText(/Saving the fact's text takes it off the list/)).toBeInTheDocument();
      expect(within(rowOf("Out of date", "upload-backoff")).getByText("Linked code changed")).toBeInTheDocument();
      view.unmount();
      vi.mocked(curatorStatus).mockClear();
    }
    // With no other stale fact the card says so, and still what it leaves out.
    await show({ ...FULL, stale: { items: [], unavailable: "", citing_unavailable: "too_large" } });
    const empty = within(card("Out of date"));
    expect(empty.getByText("Nothing to do")).toBeInTheDocument();
    expect(empty.getByText(said.too_large as string)).toBeInTheDocument();
  });

  it("shows days, readers and sessions", async () => {
    const { container } = await show({
      pin: {
        items: [
          candidate("deploy-checklist", { count: 5, readers: 4, sessions: 9 }),
          candidate("oncall-rota", { count: 1, readers: 4, sessions: 0 }),
          candidate("vpn-setup", { count: 0, readers: 1, sessions: 1 }),
        ],
        unavailable: "",
        partial: null,
      },
    });
    // The sentence under the title; the Count column keeps the days.
    const both = within(rowOf("Worth pinning", "deploy-checklist"));
    expect(both.getByText(PIN_TITLE)).toBeInTheDocument();
    expect(both.getByText("Served on 5 of 7 days to 4 readers in 9 sessions")).toBeInTheDocument();
    expect(both.getByText("5")).toBeInTheDocument();
    // No read named a session: none is printed as 0.
    expect(
      within(rowOf("Worth pinning", "oncall-rota")).getByText("Served on 1 of 7 days to 4 readers"),
    ).toBeInTheDocument();
    expect(
      within(rowOf("Worth pinning", "vpn-setup")).getByText("Served on 0 of 7 days to 1 reader in 1 session"),
    ).toBeInTheDocument();
    // A whole section says nothing above its table.
    expect(within(card("Worth pinning")).queryByText(BREADTH_UNREAD.title)).toBeNull();
    expect(await axeViolations(container)).toEqual([]);
  });

  it("shows days alone when readers were not read", async () => {
    await show({
      ...FULL,
      pin: {
        items: [
          candidate("not-counted", { count: 5, readers: null, sessions: null }),
          // A server one release behind sends neither field.
          candidate("from-an-older-server", { count: 4 }),
        ],
        unavailable: "",
      },
    });
    const pins = within(card("Worth pinning"));
    expect(within(rowOf("Worth pinning", "not-counted")).getByText("Served on 5 of 7 days")).toBeInTheDocument();
    expect(
      within(rowOf("Worth pinning", "from-an-older-server")).getByText("Served on 4 of 7 days"),
    ).toBeInTheDocument();
    expect(pins.queryByText(/days to \d/)).toBeNull();
    // A finding of another code carries no such line.
    expect(within(card("Pins to remove")).queryByText(/Served on \d/)).toBeNull();
  });

  it("prints the section line when breadth was not read", async () => {
    await show({
      pin: {
        items: [candidate("deploy-checklist", { count: 3, readers: null, sessions: null })],
        unavailable: "",
        partial: BREADTH_UNREAD,
      },
      unpin: { items: [], unavailable: "", partial: null },
    });
    const pins = within(card("Worth pinning"));
    // Above the table, in the server's words: the list is not every candidate.
    const line = pins.getByText(BREADTH_UNREAD.title);
    expect(line.compareDocumentPosition(pins.getByRole("table")) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(within(rowOf("Worth pinning", "deploy-checklist")).getByText("Served on 3 of 7 days")).toBeVisible();
    expect(within(card("Pins to remove")).queryByText(BREADTH_UNREAD.title)).toBeNull();
  });

  it("skips a section the server did not send", async () => {
    // A server on an earlier build answers three sections; a null is a section not computed.
    await show({
      proposals: FULL.proposals,
      flagged: FULL.flagged,
      stale: { items: [], unavailable: "" },
      pin: null,
    });
    expect(cards()).toEqual(["Proposals", "Needs a second look", "Out of date"]);
    expect(screen.queryByRole("meter")).toBeNull();
    expect(screen.getAllByText("Nothing to do")).toHaveLength(1);
  });

  it("links a finding to its row and prints no op or role name", async () => {
    // The answer names the write of each finding and the role it needs; the tab shows neither.
    const apply = { op: "memory.update_by_id", required_role: "admin", args: { memory_id: "id-refund-window" } };
    // Two people hold a fact under `tone`, and failed runs relied on the key: a finding each.
    const tone = (who: string) =>
      finding("tone", "graded_fails", "Relied on by runs graded fail", { memory_id: `id-tone-${who}`, count: 2 });
    const flagged = {
      items: [...(FULL.flagged?.items ?? []), tone("alice"), tone("bob")].map((f) => ({ ...f, apply })),
      unavailable: "",
    };
    const holders: Record<string, MemoryById> = {
      "id-refund-window": held("id-refund-window", "refund-window"),
      "id-tone-alice": held("id-tone-alice", "tone", { user_id: "alice" }),
      "id-tone-bob": held("id-tone-bob", "tone", { user_id: "bob", session_id: "s-9" }),
    };
    vi.mocked(getMemoryById).mockImplementation(async (_org, id) => must(holders[id], `the row of ${id}`));
    const { container } = await show({ ...FULL, flagged });
    const look = within(card("Needs a second look"));
    const opened = () => {
      const { inspectedMemoryKey: key, inspectedAgent: agent, inspectedOwner: owner } = useStore.getState();
      return { key, agent, owner };
    };

    await userEvent.click(look.getByRole("button", { name: "refund-window" }));
    // The drawer opens the fact the finding lists, read under the identity that holds it.
    await waitFor(() =>
      expect(opened()).toEqual({ key: "refund-window", agent: "support", owner: { user_id: "-", session_id: "-" } }),
    );
    // The holder is read by the finding's id, without a high-sensitivity value.
    const [org, id, opts] = vi.mocked(getMemoryById).mock.calls[0];
    expect([org, id, opts?.omit_high_value]).toEqual(["acme", "id-refund-window", true]);

    // Each finding of a key two identities hold opens its own holder's fact.
    const [alice, bob] = look.getAllByRole("button", { name: "tone" });
    act(() => useStore.getState().inspect(null));
    await userEvent.click(alice);
    await waitFor(() =>
      expect(opened()).toEqual({ key: "tone", agent: "support", owner: { user_id: "alice", session_id: "-" } }),
    );
    act(() => useStore.getState().inspect(null));
    await userEvent.click(bob);
    await waitFor(() =>
      expect(opened()).toEqual({ key: "tone", agent: "support", owner: { user_id: "bob", session_id: "s-9" } }),
    );

    expect(container.textContent).not.toMatch(/memory\.|curator\.|_by_id/);
    expect(container.textContent).not.toMatch(/\b(admin|writer|viewer)\b/i);
  });

  it("says on the row that a finding's fact did not open, and why a read of it failed", async () => {
    await show(FULL);
    const look = "Needs a second look";
    const press = (key: string) => userEvent.click(within(card(look)).getByRole("button", { name: key }));
    const said = async (key: string) => (await within(rowOf(look, key)).findByRole("status")).textContent;
    // The read by id answers no row for a deleted fact, and for a live one whose id a
    // restored copy the person also reads holds: the line names neither as the cause.
    const unopened =
      "This fact can't be opened from here. It may have been deleted; if not, open it by its key in Memories.";

    vi.mocked(getMemoryById).mockResolvedValueOnce({ ...held("", ""), found: false });
    await press("refund-window");
    expect(await said("refund-window")).toBe(unopened);

    // A row the id names in another namespace is not the fact the tab listed.
    vi.mocked(getMemoryById).mockResolvedValueOnce(held("id-sla-hours", "sla-hours", { namespace: "restored" }));
    await press("sla-hours");
    expect(await said("sla-hours")).toBe(unopened);
    // One line at a time: the row pressed last says why it did not open.
    expect(within(rowOf(look, "refund-window")).queryByRole("status")).toBeNull();

    // A failed read says why in the dashboard's words for an error: the wait a limit
    // names, and the request id.
    vi.mocked(getMemoryById).mockRejectedValueOnce(
      new ApiError({
        status: 429,
        code: "RATE_LIMITED",
        message: "namespace 'team' exceeded its rate limit",
        detail: { category: "capacity", retryable: true, retry_after_s: 4 },
        requestId: "r7",
      }),
    );
    await press("refund-window");
    expect(await said("refund-window")).toBe(
      "Couldn't open this fact: Over a limit for now — namespace 'team' exceeded its rate limit. Try again in 4 s. Request id r7.",
    );
    expect(within(rowOf(look, "sla-hours")).queryByRole("status")).toBeNull();

    // A failure only a change to the setup clears is not told to try again.
    vi.mocked(getMemoryById).mockRejectedValueOnce(
      new ApiError({
        status: 503,
        code: "SCHEMA_PENDING",
        message: "migration 0412 is not applied",
        detail: { category: "configuration", retryable: false },
      }),
    );
    await press("sla-hours");
    expect(await said("sla-hours")).toBe(
      "Couldn't open this fact: Loom's database is not upgraded for this yet — migration 0412 is not applied. Trying again won't help until that's changed.",
    );
    // Nothing opened, and no key was read in place of an id.
    expect(useStore.getState().inspectedMemoryKey).toBeNull();
    expect(getMemoryById).toHaveBeenCalledTimes(4);
  });

  it("says a list holds the first findings when it is as long as the tab asked for", async () => {
    const many = (n: number) =>
      Array.from({ length: n }, (_, i) => finding(`fact-${i}`, "harm_reported", "Reported harmful"));
    await show({
      ...FULL,
      flagged: { items: many(20), unavailable: "" },
      stale: { items: many(19), unavailable: "" },
    });
    // The tab asks each section for 20 findings; the answer carries no total.
    expect(vi.mocked(curatorStatus).mock.calls[0][1]).toMatchObject({ limit: 20 });
    expect(within(card("Needs a second look")).getByText("The first 20 are listed.")).toBeInTheDocument();
    expect(within(card("Out of date")).queryByText(/are listed/)).toBeNull();
    expect(within(card("Worth pinning")).queryByText(/are listed/)).toBeNull();
  });

  it("moves through the findings with the arrow keys, and leaves them to the page when none is listed", async () => {
    await show(FULL);
    // A cancelled key: the list took it, and the first finding has the focus.
    expect(fireEvent.keyDown(document.body, { key: "ArrowDown" })).toBe(false);
    expect(within(card("Needs a second look")).getByRole("button", { name: "refund-window" })).toHaveFocus();
    cleanup();

    // Every list empty, unavailable or absent: the keys scroll the page.
    const none = { items: [], unavailable: "" };
    await show({ ...FULL, flagged: { items: [], unavailable: "too_large" }, stale: none, pin: none, unpin: null });
    expect(fireEvent.keyDown(document.body, { key: "ArrowDown" })).toBe(true);
    expect(fireEvent.keyDown(document.body, { key: "ArrowUp" })).toBe(true);
  });

  it("says the findings are not available when the server lacks the op", async () => {
    vi.mocked(curatorStatus).mockRejectedValueOnce(new ApiError({ status: 404 }));
    seed("admin");
    const { container } = render(<CuratorPanel />);
    expect(await screen.findByText("The curator's findings are not available on this deployment yet.")).toBeVisible();
    expect(container).toHaveTextContent(/^The curator's findings are not available on this deployment yet\.$/);
    expect(screen.queryByRole("alert")).toBeNull();
    expect(screen.queryByRole("button")).toBeNull();
    expect(curatorStatus).toHaveBeenCalledTimes(1);
  });

  it("shows the error state with Retry for any other failure, and reads again", async () => {
    vi.mocked(curatorStatus).mockRejectedValueOnce(new ApiError({ status: 500, message: "boom" }));
    vi.mocked(curatorStatus).mockResolvedValueOnce(FULL);
    seed("admin");
    render(<CuratorPanel />);
    expect(await screen.findByRole("alert")).toHaveTextContent("Couldn't load the curator's findings");
    expect(screen.queryByText(/not available on this deployment/)).toBeNull();
    await userEvent.click(screen.getByRole("button", { name: "Retry" }));
    await waitFor(() => expect(cards()).toEqual(CARDS));
    expect(curatorStatus).toHaveBeenCalledTimes(2);
  });
});

/** A time `hours` from now (before it when negative), as the run ledger serves one. */
const at = (hours: number) => new Date(Date.now() + hours * 3_600_000).toISOString();

/** The newest pass as the report serves it: started an hour and a half ago. */
const lastPass = (over: Partial<CuratorLastPass> = {}): CuratorLastPass => ({
  run_id: "cur-1800000000",
  started_at: at(-1.5),
  status: "completed",
  outcome: "ok",
  duration_ms: 1500,
  mode: "findings",
  counts: { flagged: 2 },
  ...over,
});

const passCard = () => within(card("Scheduled pass"));

describe("CuratorPanel's scheduled pass", () => {
  // Fails when the state is not said above the cards, the last pass is missing, or the link
  // opens anything but the curator's runs.
  it("shows the state line and links to the pass history", async () => {
    await show({ ...FULL, mode: "findings", state: "ok", next_due_at: at(22.5), last_pass: lastPass() });
    expect(cards()).toEqual(["Scheduled pass", ...CARDS]);
    expect(passCard().getByText("On")).toBeInTheDocument();
    expect(passCard().getByText(/^The next pass is due in 22h \(.+ UTC\)\.$/)).toBeInTheDocument();
    expect(passCard().getByText(/^Last pass/)).toHaveTextContent(/^Last pass 1h ago: counted every section$/);
    // One link, to the passes on the Runs page; no link to a single pass.
    expect(passCard().getAllByRole("button")).toHaveLength(1);
    await userEvent.click(passCard().getByRole("button", { name: "Pass history" }));
    expect(useStore.getState().view).toBe("runs");
    expect(new URLSearchParams(window.location.search).get("agent")).toBe("loom-curator");
    expect(window.location.pathname).toBe("/runs");
  });

  // Fails when a state is said in another's words: an off namespace told a pass is due, a
  // stopped worker shown as on, a failed pass shown as counted. `due` is the hours from now
  // to the time the server names: none where no pass will run, the time of the call for a
  // namespace with no pass.
  it.each([
    {
      state: "off",
      badge: "Off",
      says: /^No scheduled pass reads this namespace\. .* computed each time the tab opens, in either mode\.$/,
      due: null,
      pass: null,
    },
    {
      state: "deployment_off",
      badge: "Not running",
      says: /^An operator has not turned the curator on for this deployment, so no scheduled pass runs\./,
      due: null,
      pass: null,
    },
    { state: "waiting", badge: "On", says: /^The first pass is due now\.$/, due: 0, pass: null },
    {
      state: "overdue",
      badge: "Overdue",
      says: /^A pass was due 2h ago \(.+ UTC\)\. The worker is behind or stopped\.$/,
      due: -2.5,
      pass: /^Last pass 1h ago: still running$/,
    },
    {
      state: "failed",
      badge: "Failed",
      says: /^The last pass failed\. The next is due in 22h \(.+ UTC\)\.$/,
      due: 22.5,
      pass: /^Last pass 1h ago: failed: it never finished$/,
    },
  ])("says the $state state in its own words", async ({ state, badge, says, due, pass }) => {
    await show({
      ...FULL,
      mode: state === "off" ? "off" : "findings",
      state,
      next_due_at: due === null ? null : at(due),
      last_pass:
        state === "overdue"
          ? lastPass({ status: "active", outcome: "" })
          : state === "failed"
            ? lastPass({ status: "failed", outcome: "abandoned" })
            : null,
    });
    expect(passCard().getByText(badge)).toBeInTheDocument();
    expect(passCard().getByText(says)).toBeInTheDocument();
    if (pass) expect(passCard().getByText(/^Last pass/)).toHaveTextContent(pass);
    else expect(passCard().queryByText(/^Last pass/)).toBeNull();
    // The findings are computed whatever the state: every card is under the line.
    expect(cards()).toEqual(["Scheduled pass", ...CARDS]);
    expect(passCard().getByRole("button", { name: "Pass history" })).toBeVisible();
  });

  // Fails when a due time already reached is said as a time ago: until a pass is two ticks
  // late the state is not `overdue`, and the worker's next tick takes it.
  it.each([
    { state: "ok", pass: lastPass(), says: /^The next pass is due now\.$/ },
    {
      state: "failed",
      pass: lastPass({ status: "failed", outcome: "error" }),
      says: /^The last pass failed\. The next is due now\.$/,
    },
  ])("says a due time the $state state has reached as now", async ({ state, pass, says }) => {
    await show({ ...FULL, mode: "findings", state, next_due_at: at(-0.05), last_pass: pass });
    expect(passCard().getByText(says)).toBeInTheDocument();
    expect(passCard().queryByText(/ago \(/)).toBeNull();
  });

  // Fails when a state or an outcome a later server names breaks the tab or is shown as one
  // this build knows.
  it("shows a state and an outcome it has no words for without guessing", async () => {
    await show({ ...FULL, mode: "assist", state: "paused", last_pass: lastPass({ outcome: "budget_spent" }) });
    expect(passCard().queryByText("On")).toBeNull();
    expect(passCard().getByText(/^Last pass/)).toHaveTextContent(/^Last pass 1h ago: budget_spent$/);
    expect(passCard().getByRole("button", { name: "Pass history" })).toBeVisible();
    expect(cards()).toEqual(["Scheduled pass", ...CARDS]);
  });

  // Fails when a server on a build without the state gets a state line, a link or a card
  // for it.
  it("omits the state line for a server that does not send it", async () => {
    await show(FULL);
    expect(cards()).toEqual(CARDS);
    expect(screen.queryByRole("region", { name: "Scheduled pass" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Pass history" })).toBeNull();
    cleanup();
    // The same for a state sent as null.
    await show({ ...FULL, state: null, last_pass: lastPass() });
    expect(cards()).toEqual(CARDS);
    expect(screen.queryByText(/^Last pass/)).toBeNull();
  });

  const need = (code: string, needed_for: string, changed_by: string, met: boolean): CuratorSetup => ({
    code,
    title: `Title of ${code}`,
    needed_for,
    met,
    changed_by,
  });
  const SETUP = [
    need("deployment_on", "pass", "operator", false),
    need("mode", "pass", "namespace_admin", true),
    need("model_on", "opinions", "org_admin", false),
    need("guide", "opinions", "namespace_admin", false),
    need("gaps_on", "drafts", "operator", false),
    // A purpose and a role a later server names are shown by their codes.
    need("reports_on", "reports", "reviewer", false),
  ];
  /** Clears the panel and the read it made, for the next one in the same test. */
  const again = () => {
    cleanup();
    vi.mocked(curatorStatus).mockClear();
  };
  const unmet = () =>
    passCard()
      .queryAllByRole("listitem")
      .map((item) => item.textContent);

  // Fails when a met entry is listed, when an unmet one is listed without what it is
  // needed for or who can change it, or when a mode that asks no model lists what only
  // the opinions or a draftable question need.
  it("lists unmet setup entries with what each is needed for and who can change it", async () => {
    await show({ ...FULL, mode: "assist", state: "deployment_off", next_due_at: null, setup: SETUP });
    expect(passCard().getByText("Not met yet:")).toBeInTheDocument();
    expect(unmet()).toEqual([
      "Title of deployment_on. Needed for a pass. An operator of this deployment can change this.",
      "Title of model_on. Needed for model opinions. An org admin can change this.",
      "Title of guide. Needed for model opinions. A namespace admin can change this.",
      "Title of gaps_on. Needed for a draftable question. An operator of this deployment can change this.",
      "Title of reports_on. Needed for reports. reviewer can change this.",
    ]);
    expect(passCard().queryByText(/Title of mode\./)).toBeNull();
    again();
    // A mode that asks no model needs what a pass needs, and nothing more.
    await show({ ...FULL, mode: "findings", state: "deployment_off", next_due_at: null, setup: SETUP });
    expect(unmet()).toEqual([
      "Title of deployment_on. Needed for a pass. An operator of this deployment can change this.",
    ]);
    again();
    // Off asks for no pass, and a list with every entry met is not drawn.
    await show({ ...FULL, mode: "off", state: "off", next_due_at: null, setup: SETUP });
    expect(unmet()).toEqual([]);
    again();
    const met = SETUP.map((entry) => ({ ...entry, met: true }));
    await show({ ...FULL, mode: "assist", state: "ok", next_due_at: at(22.5), setup: met });
    expect(unmet()).toEqual([]);
    expect(passCard().queryByText("Not met yet:")).toBeNull();
  });

  // Fails when an assist pass does not say how its model work ended, its calls or its
  // cost, when the spend is not set against the curator's share, or when a pass that calls
  // no model gets the line.
  it("shows the model work of an assist pass and its spend against the curator's share", async () => {
    const assist = lastPass({ mode: "assist", model: "over_cap", llm_calls: 3, spend_usd: 0.12 });
    const budget = { cap_usd: 0.4, spent_24h_usd: 0.5, curator_cap_usd: 0.1, curator_spent_24h_usd: 0.12 };
    await show({ ...FULL, mode: "assist", state: "ok", next_due_at: at(22.5), last_pass: assist, budget });
    expect(passCard().getByText(/^Model work of the last pass/)).toHaveTextContent(
      "Model work of the last pass: the curator's share of the daily cost cap was spent; 3 calls, $0.1200. " +
        "The curator spent $0.1200 of its $0.1000 share of the daily cost cap over the current hour and the 24 before it.",
    );
    again();
    // A code this build has no words for is shown as it is; no cap and an unread budget say so.
    const later = lastPass({ mode: "assist", model: "queued", llm_calls: 1, spend_usd: 0 });
    const uncapped = { ...budget, cap_usd: 0, curator_cap_usd: 0 };
    await show({ ...FULL, mode: "assist", state: "ok", next_due_at: at(22.5), last_pass: later, budget: uncapped });
    expect(passCard().getByText(/^Model work of the last pass/)).toHaveTextContent(
      "Model work of the last pass: queued; 1 call, $0.0000. " +
        "The curator spent $0.1200 over the current hour and the 24 before it. This namespace has no daily cost cap.",
    );
    again();
    const unread = { ...budget, unavailable: "unreadable" };
    await show({ ...FULL, mode: "assist", state: "ok", next_due_at: at(22.5), last_pass: assist, budget: unread });
    expect(passCard().getByText(/^Model work of the last pass/)).toHaveTextContent(
      /3 calls, \$0\.1200\. The curator's spend could not be read\.$/,
    );
    again();
    // A pass in a mode that calls no model has no model work.
    const findings = lastPass({ model: "not_called", llm_calls: 0, spend_usd: 0 });
    await show({ ...FULL, mode: "findings", state: "ok", next_due_at: at(22.5), last_pass: findings, budget });
    expect(passCard().queryByText(/^Model work/)).toBeNull();
  });

  // Fails when a role below admin is shown a finding or a card, is not shown the newest
  // pass the run list serves it, or is shown a caller's run filed under the curator's name.
  it("shows a viewer the newest pass from the run list and no findings", async () => {
    // A projected row: the fields the tab asks the run list for.
    const run = (run_id: string, outcome: string): RunRow => {
      const row: Partial<RunRow> = {
        run_id,
        agent: "loom-curator",
        status: "completed",
        started_at: at(-1.5),
        metadata: { outcome },
      };
      return row as RunRow;
    };
    vi.mocked(listRunsPage).mockResolvedValue({ runs: [run("cur-1800000000", "time_bound")], total: 1, paged: true });
    seed("viewer");
    const { container } = render(<CuratorPanel />);
    expect(await screen.findByText(/^Last pass/)).toHaveTextContent(
      /^Last pass 1h ago: reached its time limit and counted part of the sections$/,
    );
    expect(screen.getByText("Needs admin on team. An admin of it can grant that.")).toBeVisible();
    // The pass line and the role line are the whole tab.
    expect(container).toHaveTextContent(
      /^Last pass 1h ago: .*sections\s*Needs admin on team\. An admin of it can grant that\.$/,
    );
    expect(cards()).toEqual([]);
    expect(screen.queryByRole("button")).toBeNull();
    expect(curatorStatus).not.toHaveBeenCalled();
    // One read of the run list: the curator's newest run.
    expect(listRunsPage).toHaveBeenCalledTimes(1);
    const [scope, asked] = vi.mocked(listRunsPage).mock.calls[0];
    expect(scope).toEqual({ org: "acme", namespace: "team" });
    expect(asked).toMatchObject({ agent: "loom-curator", limit: 1 });
    cleanup();

    // A run a caller filed under the curator's name is no pass: the role line alone.
    vi.mocked(listRunsPage).mockResolvedValue({ runs: [run("r-named", "ok")], total: 1, paged: true });
    seed("writer");
    const named = render(<CuratorPanel />);
    await waitFor(() => expect(listRunsPage).toHaveBeenCalledTimes(2));
    expect(named.container).toHaveTextContent(/^Needs admin on team\. An admin of it can grant that\.$/);
    cleanup();

    // So does a run list that cannot be read.
    vi.mocked(listRunsPage).mockRejectedValue(new ApiError({ status: 500, message: "boom" }));
    seed("viewer");
    const failed = render(<CuratorPanel />);
    await waitFor(() => expect(listRunsPage).toHaveBeenCalledTimes(3));
    expect(failed.container).toHaveTextContent(/^Needs admin on team\. An admin of it can grant that\.$/);
    expect(screen.queryByRole("alert")).toBeNull();
  });
});

describe("CuratorPanel's Stewardship card", () => {
  const stewardship = (over: Partial<CuratorStewardship> = {}): CuratorStewardship => ({
    by_state: { overdue: 3, due: 1 },
    nobody_to_act: 2,
    reminder_inbox: "ops",
    inbox_ok: true,
    last_reminder: null,
    unavailable: "",
    ...over,
  });
  const stewardCard = () => within(card("Stewardship"));
  const NOT_POSTED = "Reminders are not posted: the inbox ops does not belong to the namespace.";

  // Fails when a state is drawn as its raw word or left out, or a number is not the server's.
  it("the Stewardship card labels every state the server can send", async () => {
    const text = await generatedOpsText();
    if (text === null) return; // a frontend-only checkout has no SDK tree
    const line = /export interface StewardshipItem \{[^}]*?\n {2}state\?: ([^;]+);/.exec(text);
    const states = [...(line?.[1] ?? "").matchAll(/"([a-z_]+)"/g)].map((m) => m[1]);
    expect(states.length).toBeGreaterThan(0);
    const { container } = await show({
      ...FULL,
      stewardship: stewardship({ by_state: Object.fromEntries(states.map((s, i) => [s, i + 1])), nobody_to_act: 40 }),
    });
    // After the Proposals card, in the order the server sent the states.
    expect(cards()).toEqual(["Proposals", "Stewardship", ...CARDS.slice(1)]);
    const shown = stewardCard();
    states.forEach((state, i) => {
      expect(shown.queryByText(state)).toBeNull();
      const figure = must(shown.getByText(STATE_LABEL[state]).closest("[class]")?.parentElement, state);
      expect(figure).toHaveTextContent(new RegExp(`${STATE_LABEL[state]}\\s*${i + 1}$`));
    });
    expect(shown.getByText("Nobody to act")).toBeInTheDocument();
    expect(shown.getByText("40")).toBeInTheDocument();
    expect(shown.getByText("Reminders: inbox ops")).toBeInTheDocument();
    expect(shown.queryByText(/Last reminder/)).toBeNull();
    expect(await axeViolations(container)).toEqual([]);

    // The card's link opens the tab that lists the items.
    await userEvent.click(shown.getByRole("button", { name: "Open Stewardship" }));
    expect(useStore.getState().view).toBe("admin:review_queue");
    expect(new URLSearchParams(window.location.search).get("tab")).toBe("stewardship");
  });

  // Fails when a state with no item, or a namespace with nothing waiting, draws a figure.
  it("a state with no item draws no figure, and no count says nothing needs attention", async () => {
    await show({ stewardship: stewardship({ by_state: { overdue: 0, current: 4 }, nobody_to_act: 0 }) });
    expect(stewardCard().getByText("Up to date")).toBeInTheDocument();
    expect(stewardCard().queryByText("Overdue")).toBeNull();
    expect(stewardCard().queryByText("Nobody to act")).toBeNull();
    cleanup();
    await show({ stewardship: stewardship({ by_state: {}, nobody_to_act: 0, reminder_inbox: "", inbox_ok: false }) });
    expect(stewardCard().getByText("Nothing under stewardship needs attention.")).toBeInTheDocument();
    // No inbox is named: the reminder is off, which is not an inbox that fails.
    expect(stewardCard().getByText("Reminders: off")).toBeInTheDocument();
    expect(stewardCard().queryByText(/not posted/)).toBeNull();
  });

  // Fails when counts that were not computed read as zero, or the inbox is dropped with them.
  it("an unavailable section says so and still names the inbox", async () => {
    await show({ stewardship: stewardship({ by_state: {}, nobody_to_act: 0, unavailable: "too_large" }) });
    const shown = stewardCard();
    expect(
      shown.getByText(
        "Counts are not available: the namespace holds more items under stewardship than one read counts.",
      ),
    ).toBeInTheDocument();
    expect(shown.queryByText("Nothing under stewardship needs attention.")).toBeNull();
    expect(shown.getByText("Reminders: inbox ops")).toBeInTheDocument();
    cleanup();
    // A reason this build has no words for still says the counts are missing.
    await show({ stewardship: stewardship({ by_state: {}, unavailable: "another_reason" }) });
    expect(stewardCard().getByText("Counts are not available.")).toBeInTheDocument();
    expect(stewardCard().getByText("Reminders: inbox ops")).toBeInTheDocument();
  });

  // Fails when a section whose read failed, which fills no field, reads as reminders off.
  it("an unreadable section says nothing of the inbox", async () => {
    await show({ stewardship: { unavailable: "unreadable" } });
    const shown = stewardCard();
    expect(shown.getByText("The stewardship counts and the reminder could not be read just now.")).toBeInTheDocument();
    expect(shown.queryByText(/Reminders/)).toBeNull();
    expect(shown.queryByText("Nothing under stewardship needs attention.")).toBeNull();
  });

  // Fails when an inbox the namespace no longer owns reads as one that gets reminders, or
  // its last reminder links to a task the Tasks page cannot open.
  it("inbox_ok false says reminders are not posted", async () => {
    await show({
      stewardship: stewardship({
        inbox_ok: false,
        last_reminder: { task_id: "task-6", week: "2027-W02", status: "blocked", created_at: "2027-01-11 08:00:00" },
      }),
    });
    expect(stewardCard().getByText(NOT_POSTED)).toBeInTheDocument();
    expect(stewardCard().queryByText("Reminders: inbox ops")).toBeNull();
    expect(stewardCard().getByText(/Last reminder: week 2027-W02/)).toBeInTheDocument();
    expect(stewardCard().queryByRole("button", { name: "Open the task" })).toBeNull();
  });

  // Fails when the newest reminder is not named, its status is a raw code, or its link
  // opens another inbox or task.
  it("the last reminder links to its task", async () => {
    const created_at = new Date(Date.now() - 2 * 3_600_000).toISOString().replace(/\.\d+Z$/, "");
    await show({
      stewardship: stewardship({
        last_reminder: { task_id: "task-7", week: "2027-W03", status: "wont_do", created_at },
      }),
    });
    const last = must(
      stewardCard()
        .getByText(/Last reminder/)
        .closest("p"),
      "the last reminder's line",
    );
    expect(last).toHaveTextContent(/^Last reminder: week 2027-W03, won't do, 2h ago\.\s*Open the task$/);
    await userEvent.click(within(last).getByRole("button", { name: "Open the task" }));
    expect(useStore.getState().view).toBe("tasks");
    const query = new URLSearchParams(window.location.search);
    expect(query.get("inbox")).toBe("ops");
    expect(query.get("task")).toBe("task-7");
    cleanup();
    // A status this build has no words for is shown as the server sent it.
    await show({
      stewardship: stewardship({
        last_reminder: { task_id: "task-8", week: "2027-W04", status: "archived", created_at },
      }),
    });
    expect(stewardCard().getByText(/week 2027-W04, archived,/)).toBeInTheDocument();
  });

  // Fails when the tab draws a card from nothing, or names a section a server on an
  // earlier build refuses.
  it("a server without the section shows no card", async () => {
    await show(FULL);
    expect(cards()).toEqual(CARDS);
    expect(screen.queryByRole("region", { name: "Stewardship" })).toBeNull();
    expect(vi.mocked(curatorStatus).mock.calls[0][1]).not.toHaveProperty("sections");
    cleanup();
    await show({ ...FULL, stewardship: null });
    expect(screen.queryByRole("region", { name: "Stewardship" })).toBeNull();
  });
});

describe("CuratorPanel's Drafted answers card", () => {
  const draft = (n: number): CuratorDraft => ({
    candidate_id: `candidate-${n}`,
    memory_key: `curator/gap/00${n}`,
    content_sha256: "a".repeat(64),
    question: "what is the refund window",
    question_state: "current",
    evidence: { verdict: "found", passage: "The refund window is thirty days.", quote_spans: [[4, 17]] },
  });
  const draftsCard = () => within(card("Drafted answers"));

  // Fails when the open drafts are not counted against the cap, when a draft has no link to
  // its review, when the link opens another tab or names no candidate, or when the card
  // shows a passage or a question.
  it("shows drafted answers against the cap", async () => {
    const { container } = await show({
      ...FULL,
      drafts: { open: 2, cap: 20, items: [draft(1), draft(2)], unavailable: "" },
    });
    expect(cards()).toEqual(["Proposals", "Drafted answers", ...CARDS.slice(1)]);
    const shown = draftsCard();
    expect(shown.getByText(/^2 of 20 waiting for review\./)).toBeInTheDocument();
    expect(shown.getAllByRole("button").map((b) => b.textContent)).toEqual(["curator/gap/001", "curator/gap/002"]);
    expect(card("Drafted answers")).not.toHaveTextContent("thirty days");
    expect(card("Drafted answers")).not.toHaveTextContent("what is the refund window");
    expect(await axeViolations(container)).toEqual([]);

    await userEvent.click(shown.getByRole("button", { name: "Review the draft curator/gap/002" }));
    expect(useStore.getState().view).toBe("admin:review_queue");
    const query = new URLSearchParams(window.location.search);
    expect(query.get("tab")).toBe("learnings");
    expect(query.get("candidate")).toBe("candidate-2");
  });

  // Fails when a namespace with no draft shows a count or a list, when a section that could
  // not be read says no draft waits, or when a server without the section draws the card.
  it("says when no draft waits, when the section was not read, and nothing without it", async () => {
    await show({ drafts: { open: 0, cap: 20, items: [], unavailable: "" } });
    expect(draftsCard().getByText("No drafts waiting")).toBeInTheDocument();
    expect(draftsCard().queryByRole("button")).toBeNull();
    cleanup();
    vi.mocked(curatorStatus).mockClear();
    await show({ drafts: { open: 0, cap: 20, items: [], unavailable: "unreadable" } });
    expect(draftsCard().getByText("The drafted answers could not be read just now.")).toBeInTheDocument();
    expect(draftsCard().queryByText("No drafts waiting")).toBeNull();
    cleanup();
    vi.mocked(curatorStatus).mockClear();
    await show(FULL);
    expect(screen.queryByRole("region", { name: "Drafted answers" })).toBeNull();
  });
});
