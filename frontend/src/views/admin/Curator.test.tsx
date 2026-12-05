import { act, cleanup, fireEvent, render, screen, waitFor, within } from "../../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { getMemoryById, type MemoryById, type MyNamespaceEntry, type WhoAmI } from "../../api";
import { curatorStatus, type CuratorFinding, type CuratorStatus } from "../../api/curator";
import { ApiError } from "../../lib/errors";
import { resetNamespaceRoleCache } from "../../lib/namespaceRole";
import { useStore } from "../../lib/state";
import { axeViolations } from "../../test/axe";
import { must } from "../../test/must";
import { CuratorPanel } from "./Curator";

vi.mock("../../api/curator", () => ({ curatorStatus: vi.fn() }));
// The read by id that names the identity holding a finding's fact.
vi.mock("../../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api")>()),
  getMemoryById: vi.fn(),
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

const PIN_TITLE = "Served on 3 or more of the last 7 days; a pin stamps the fact with the person who pins it";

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

  it("makes no call below admin and shows the shared role line", async () => {
    seed("writer");
    const { container } = render(<CuratorPanel />);
    expect(await screen.findByText("Needs admin on team. An admin of it can grant that.")).toBeVisible();
    // The line is the whole tab: no card, no error and no sentence of the tab's own.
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
