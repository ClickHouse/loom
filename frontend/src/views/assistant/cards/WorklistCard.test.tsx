import { act, cleanup, render, screen, waitFor, within } from "../../../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { MyNamespaceEntry, NamespaceWorklist, WhoAmI, WorklistItem, WorklistKind } from "../../../api";
import { ApiError } from "../../../lib/errors";
import { resetNamespaceRoleCache } from "../../../lib/namespaceRole";
import { useStore } from "../../../lib/state";
import { axeViolations } from "../../../test/axe";
import { InsightsHarness, resetInsights } from "../../../test/insights";
import { useChat, type Turn } from "../chatStore";
import { cardLine } from "./cardStore";
import { storedCard, type TurnCard } from "./types";

// The worklist starter's card: `namespace.worklist` for the current org and namespace with
// the op's defaults. One section per kind that holds a waiting row, each row with its
// writer and how often its key was recalled; a conflict or stale row opens the memory
// drawer under its writer's identity, a proposal opens its address in the Review queue.
// The card settles nothing.

const kind = (name: string, total: number, over: Partial<WorklistKind> = {}): WorklistKind => ({
  kind: name,
  total,
  truncated: false,
  reason: `Why a ${name} row waits.`,
  settle_op: "conflicts.resolve",
  settle_role: "admin",
  ...over,
});

// A version no other number of the fixture contains.
const VERSION = 4242424242;

const item = (over: Partial<WorklistItem>): WorklistItem => ({
  kind: "conflict",
  memory_key: "deploy/window",
  memory_id: "c1",
  version: VERSION,
  agent: "sre-agent",
  user_id: "-",
  session_id: "-",
  source_class: "direct",
  sensitivity: "normal",
  updated_at: "2026-09-18T08:00:00",
  served_count: 12,
  served_agents: 3,
  last_served_at: "2026-09-19T07:00:00",
  used_count: 0,
  harm_count: 0,
  verified_by: "",
  verified_at: null,
  ...over,
});

const WORKLIST: NamespaceWorklist = {
  org: "dev",
  namespace: "team-alerts",
  computed_at: "2026-09-19T08:00:00",
  window_days: 30,
  kinds: [
    kind("conflict", 12, { truncated: true, reason: "The row contradicts another live row." }),
    kind("proposal", 1, { reason: "The row was written as a proposal.", settle_op: "memory.proposal_decide" }),
    kind("stale_verification", 0, { reason: "The verification went stale.", settle_op: "memory.verify" }),
  ],
  items: [
    // Two live copies of one key, written by two identities.
    item({ memory_id: "c1", agent: "sre-agent", used_count: 4, harm_count: 1 }),
    item({ memory_id: "c2", agent: "release-bot", user_id: "ada" }),
    item({
      kind: "proposal",
      memory_id: "p1",
      memory_key: "oncall/rota",
      agent: "curator",
      served_count: 0,
      served_agents: 0,
      last_served_at: null,
    }),
  ],
  served_recorded: true,
  served_covers: "The served count holds retrieval reads by a named agent or consumer.",
};

vi.mock("../../../api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../../../api")>();
  return {
    ...actual,
    listMine: vi.fn(async () => []),
    isAuthDisabled: () => false,
    namespaceWorklist: vi.fn(async () => WORKLIST),
  };
});
import { namespaceWorklist } from "../../../api";

const row = (namespace: string, role: MyNamespaceEntry["role"]): MyNamespaceEntry => ({
  namespace,
  role,
  status: "active",
  visibility: "private",
  description: "",
  joined_at: null,
  is_new: false,
});

const person: WhoAmI = {
  authenticated: true,
  subject: "o@example.com",
  org: "dev",
  roles: ["USER"],
  namespaces: ["team-alerts"],
};

const STARTER = "What waits for a decision here?";
const ADMIN_LINE = "A namespace admin resolves conflicts and decides proposals in the Review queue.";
const CLOSING = "Learnings, duplicates and definitions are decided in the Review queue and are not listed here.";
const ABSENT = "The worklist is not available on this deployment yet.";

/** Choose the worklist starter; the card, once its read landed. */
async function openWorklist(answer: NamespaceWorklist = WORKLIST) {
  vi.mocked(namespaceWorklist).mockResolvedValueOnce(answer);
  render(<InsightsHarness />);
  await userEvent.click(await screen.findByRole("button", { name: STARTER }));
  const card = await screen.findByTestId("assistant-card");
  await within(card).findByTestId("assistant-card-provenance");
  return card;
}

/** A kind's section of the card, by its heading. */
const section = (card: HTMLElement, heading: string) =>
  within(card).getByRole("heading", { name: heading }).closest("section") as HTMLElement;

const rowsOf = (card: HTMLElement, heading: string) => within(section(card, heading)).getAllByRole("listitem");

// A signed-in token with these claims; the page reads its scope from them, unverified.
const b64 = (o: object) => btoa(JSON.stringify(o)).replace(/=+$/, "");
const token = (claims: object) => `${b64({ alg: "HS256" })}.${b64({ sub: "ada", ...claims })}.sig`;

describe("Assistant: the worklist card", () => {
  beforeEach(() => {
    resetInsights();
    vi.clearAllMocks();
    resetNamespaceRoleCache();
    useStore.setState({
      authed: true,
      whoami: person,
      myNamespaces: [row("team-alerts", "admin")],
      identity: { org: "dev", namespace: "team-alerts", agent: "loom-ui" },
      view: "memories",
      inspectedMemoryKey: null,
      inspectedAgent: "",
      inspectedOwner: null,
    });
  });
  afterEach(() => {
    cleanup();
    resetInsights();
    localStorage.clear();
    useStore.setState({ whoami: null, myNamespaces: null, identity: null, inspectedMemoryKey: null });
  });

  it("lists each kind with its reason and its count", async () => {
    const card = await openWorklist();
    // The read carries the panel's org and namespace and the op's defaults: no window, no limit.
    expect(vi.mocked(namespaceWorklist).mock.calls[0][0]).toEqual({ org: "dev", namespace: "team-alerts" });
    expect(within(card).getByRole("heading", { name: "Worklist" })).toBeInTheDocument();

    // A kind with waiting rows is a section, in the answer's order; an empty one is not drawn.
    const headings = within(card)
      .getAllByRole("heading", { level: 4 })
      .map((h) => h.textContent);
    expect(headings).toEqual(["Conflicts", "Proposals"]);
    expect(within(card).queryByRole("heading", { name: "Stale verifications" })).toBeNull();

    // More rows wait than are listed: the heading says how many of them show.
    const conflicts = section(card, "Conflicts");
    expect(conflicts).toHaveTextContent("2 of 12 listed");
    expect(conflicts).toHaveTextContent("The row contradicts another live row.");
    expect(rowsOf(card, "Conflicts")).toHaveLength(2);
    const proposals = section(card, "Proposals");
    expect(proposals).toHaveTextContent("1 proposals");
    expect(proposals).not.toHaveTextContent("listed");
    expect(proposals).toHaveTextContent("The row was written as a proposal.");

    // A served key says how often and by how many; an unserved one says so.
    const [first] = rowsOf(card, "Conflicts");
    expect(first).toHaveTextContent("Recalled 12× by 3 agents in the last 30 days");
    expect(first).toHaveTextContent("used 4×, harm 1× (this row, all time)");
    expect(first).toHaveTextContent("last written");
    const [proposal] = rowsOf(card, "Proposals");
    expect(proposal).toHaveTextContent("No agent read in the last 30 days");
    expect(proposal).not.toHaveTextContent("this row, all time");

    expect(card).toHaveTextContent(CLOSING);
    // The live region's line counts every waiting row, listed or not.
    expect(cardLine("namespace.worklist", WORKLIST)).toBe("Worklist: 13 waiting.");
    // The card settles nothing.
    expect(within(card).queryByRole("button", { name: /resolve|accept|reject|verify/i })).toBeNull();
    expect(await axeViolations(card)).toEqual([]);
  });

  it("shows a kind's reason as the server words it", async () => {
    // A sentence the card holds no copy of: who may settle a kind is the server's to say.
    const reason =
      "Both rows stay marked until the pair is settled. An admin of the namespace settles it; in an agent's own namespace that agent settles it too.";
    const card = await openWorklist({
      ...WORKLIST,
      kinds: [kind("conflict", 2, { reason }), ...WORKLIST.kinds.slice(1)],
    });
    const conflicts = section(card, "Conflicts");
    expect(within(conflicts).getByText(reason)).toBeInTheDocument();
    expect(conflicts).not.toHaveTextContent("The row contradicts another live row.");
  });

  it("a conflict row opens the drawer under the writer's identity", async () => {
    const card = await openWorklist();
    const [first, second] = rowsOf(card, "Conflicts");
    await userEvent.click(within(second).getByRole("button", { name: "Open memory deploy/window" }));
    expect(useStore.getState()).toMatchObject({
      inspectedMemoryKey: "deploy/window",
      inspectedAgent: "release-bot",
      inspectedOwner: { user_id: "ada", session_id: "-" },
    });
    // The shared copy is named as such, not left to the caller's own user and session.
    await userEvent.click(within(first).getByRole("button", { name: "Open memory deploy/window" }));
    expect(useStore.getState()).toMatchObject({
      inspectedMemoryKey: "deploy/window",
      inspectedAgent: "sre-agent",
      inspectedOwner: { user_id: "-", session_id: "-" },
    });
  });

  it("a proposal row links to the proposal's address in the Review queue", async () => {
    const navigate = vi.fn();
    useStore.setState({ navigate });
    const card = await openWorklist();
    const [proposal] = rowsOf(card, "Proposals");
    expect(within(proposal).queryByRole("button", { name: "Open memory oncall/rota" })).toBeNull();
    await userEvent.click(
      within(proposal).getByRole("button", { name: "Open proposal oncall/rota in the Review queue" }),
    );
    expect(navigate).toHaveBeenCalledWith("admin:review_queue", { query: { tab: "proposals", key: "oncall/rota" } });
    expect(useStore.getState().inspectedMemoryKey).toBeNull();
  });

  it("copies of a key are told apart by their writer", async () => {
    const card = await openWorklist();
    const [first, second] = rowsOf(card, "Conflicts");
    expect(first).toHaveTextContent("deploy/window");
    expect(second).toHaveTextContent("deploy/window");
    expect(first).toHaveTextContent("sre-agent");
    expect(first).not.toHaveTextContent("release-bot");
    expect(first).not.toHaveTextContent("ada");
    expect(second).toHaveTextContent("release-bot");
    // A row filed under a user names it beside the agent.
    expect(second).toHaveTextContent("ada");
    expect(second).not.toHaveTextContent("sre-agent");
    // The copies of a key share its count.
    for (const copy of [first, second]) expect(copy).toHaveTextContent("Recalled 12× by 3 agents in the last 30 days");
  });

  it("a stale row names who verified it", async () => {
    // One conflicted row with a stale verification is an item under both kinds.
    const stale = { memory_id: "s1", memory_key: "runbook/failover", verified_by: "human:ada" };
    const card = await openWorklist({
      ...WORKLIST,
      kinds: [kind("conflict", 1), kind("proposal", 0), kind("stale_verification", 1)],
      items: [
        item({ ...stale, verified_at: "2026-09-10T08:00:00" }),
        item({ ...stale, kind: "stale_verification", verified_at: "2026-09-10T08:00:00" }),
      ],
    });
    const [row] = rowsOf(card, "Stale verifications");
    expect(row).toHaveTextContent("verified by human:ada");
    expect(within(row).getAllByRole("time")).toHaveLength(2);
    expect(within(row).getByRole("button", { name: "Open memory runbook/failover" })).toBeInTheDocument();
    expect(section(card, "Conflicts")).not.toHaveTextContent("verified by");
  });

  it("a kind the card does not know renders by its words with no link", async () => {
    const card = await openWorklist({
      ...WORKLIST,
      kinds: [...WORKLIST.kinds, kind("needs_owner", 1, { reason: "The row has no owner." })],
      items: [...WORKLIST.items, item({ kind: "needs_owner", memory_id: "n1", memory_key: "orphan/key" })],
    });
    const unknown = section(card, "Needs owner");
    expect(unknown).toHaveTextContent("The row has no owner.");
    expect(unknown).toHaveTextContent("orphan/key");
    expect(within(unknown).queryByRole("button")).toBeNull();
    // The kinds it knows keep their links.
    expect(within(section(card, "Conflicts")).getAllByRole("button", { name: /^Open memory/ })).toHaveLength(2);
  });

  it("says no read is recorded when served_recorded is false", async () => {
    const card = await openWorklist({
      ...WORKLIST,
      served_recorded: false,
      items: WORKLIST.items.map((i) => ({ ...i, served_count: 0, served_agents: 0, last_served_at: null })),
    });
    expect(card).toHaveTextContent(
      "No agent read is recorded in this namespace in the last 30 days; the order is by last write.",
    );
    // A count the namespace does not record is not a row's own zero.
    for (const li of within(card).getAllByRole("listitem")) {
      expect(li).not.toHaveTextContent("No agent read in the last");
      expect(li).not.toHaveTextContent("Recalled");
    }
  });

  it("says nothing waits when every kind is empty", async () => {
    const empty = { ...WORKLIST, kinds: WORKLIST.kinds.map((k) => ({ ...k, total: 0, truncated: false })), items: [] };
    const card = await openWorklist(empty);
    expect(within(card).getByRole("status")).toHaveTextContent("Nothing waits for a decision in this namespace.");
    expect(within(card).queryAllByRole("heading", { level: 4 })).toHaveLength(0);
    expect(within(card).queryAllByRole("listitem")).toHaveLength(0);
    expect(card).not.toHaveTextContent(CLOSING);
    expect(cardLine("namespace.worklist", empty)).toBe("Worklist: nothing waiting.");
  });

  it("shows the admin link only to a namespace admin on a linked card", async () => {
    const navigate = vi.fn();
    useStore.setState({ navigate });
    const card = await openWorklist();
    expect(card).not.toHaveTextContent(ADMIN_LINE);
    await userEvent.click(within(card).getByRole("button", { name: "Open in Review queue" }));
    expect(navigate).toHaveBeenCalledWith("admin:review_queue", { query: { tab: "conflicts" } });

    // The header moved to another namespace: the page it would open is not this card's.
    act(() => useStore.setState({ identity: { org: "dev", namespace: "other", agent: "loom-ui" } }));
    expect(within(card).queryByRole("button", { name: "Open in Review queue" })).toBeNull();
    expect(within(card).queryByRole("button", { name: /^Open (memory|proposal)/ })).toBeNull();
    expect(section(card, "Conflicts")).toHaveTextContent("deploy/window");
    expect(section(card, "Proposals")).toHaveTextContent("oncall/rota");
    cleanup();
    resetInsights();

    // A viewer reads who settles the rows, and gets no link to the admin's page.
    useStore.setState({
      myNamespaces: [row("team-alerts", "viewer")],
      identity: { org: "dev", namespace: "team-alerts", agent: "loom-ui" },
    });
    resetNamespaceRoleCache();
    const viewers = await openWorklist();
    expect(viewers).toHaveTextContent(ADMIN_LINE);
    expect(within(viewers).queryByRole("button", { name: "Open in Review queue" })).toBeNull();
  });

  it("marks a high-sensitivity row and never prints the version", async () => {
    const card = await openWorklist({
      ...WORKLIST,
      items: WORKLIST.items.map((i) => (i.memory_id === "c2" ? { ...i, sensitivity: "high" } : i)),
    });
    const [first, second] = rowsOf(card, "Conflicts");
    expect(second).toHaveTextContent("high sensitivity");
    expect(first).not.toHaveTextContent("high sensitivity");
    expect(card).not.toHaveTextContent(String(VERSION));
  });

  it("a narrowed token is told why and no request is sent", async () => {
    localStorage.setItem("loom_token_v1", token({ read_user_id: "ada" }));
    render(<InsightsHarness />);
    const starter = await screen.findByRole("button", { name: STARTER });
    expect(starter).toHaveAttribute("aria-disabled", "true");
    expect(starter).toHaveAccessibleDescription(
      "Your token is limited to one user or session; the worklist needs a token for the whole namespace.",
    );
    await userEvent.click(starter);
    expect(screen.queryByTestId("assistant-card")).toBeNull();
    expect(namespaceWorklist).not.toHaveBeenCalled();
  });

  it("says the worklist is not available when the server lacks the op", async () => {
    vi.mocked(namespaceWorklist).mockRejectedValueOnce(new ApiError({ status: 404, code: "UNKNOWN_OP" }));
    render(<InsightsHarness />);
    await userEvent.click(await screen.findByRole("button", { name: STARTER }));
    const line = await screen.findByTestId("assistant-card-refused");
    expect(line).toHaveTextContent("The worklist is not available on this deployment yet.");
    // A stated result, not a failure: muted, no alert, and nothing to read again.
    expect(line).not.toHaveAttribute("role");
    const card = screen.getByTestId("assistant-card");
    expect(within(card).queryByRole("button", { name: "Read again" })).toBeNull();
    expect(namespaceWorklist).toHaveBeenCalledTimes(1);
    // The stored copy keeps the line and not the state: a later visit, which may find the
    // op served, offers the read again.
    const shown = useChat.getState().turns[0].card as TurnCard;
    expect(shown.absent).toBe(true);
    expect(storedCard(shown)).toMatchObject({ error: line.textContent, failed: false });
    expect(storedCard(shown)).not.toHaveProperty("absent");
  });

  it("hands the focus to the card's heading when a read again finds the op absent", async () => {
    // A conversation opened again: its stored card keeps the line and offers the read.
    const stored = storedCard({ op: "namespace.worklist", args: {}, error: ABSENT, failed: false, absent: true });
    const turn: Turn = { id: "w1", question: STARTER, answer: "", state: "card", card: stored, at: 1 };
    useChat.setState({ id: "c1", namespace: "team-alerts", turns: [turn] });
    vi.mocked(namespaceWorklist).mockRejectedValueOnce(new ApiError({ status: 404, code: "UNKNOWN_OP" }));
    render(<InsightsHarness />);
    const card = await screen.findByTestId("assistant-card");
    expect(within(card).getByTestId("assistant-card-refused")).toHaveTextContent(ABSENT);
    const again = within(card).getByRole("button", { name: "Read again" });
    await waitFor(() => expect(again).not.toHaveAttribute("aria-disabled"));
    await userEvent.click(again);
    // The server still lacks the op: the pressed button leaves with the answer.
    await waitFor(() => expect(within(card).queryByRole("button", { name: "Read again" })).toBeNull());
    expect(namespaceWorklist).toHaveBeenCalledTimes(1);
    expect(within(card).getByTestId("assistant-card-refused")).toHaveTextContent(ABSENT);
    expect(within(card).getByRole("heading", { name: "Worklist" })).toHaveFocus();
  });

  it("leaves the focus where it is when the op is found absent with the focus elsewhere", async () => {
    const stored = storedCard({ op: "namespace.worklist", args: {}, error: ABSENT, failed: false, absent: true });
    const turn: Turn = { id: "w1", question: STARTER, answer: "", state: "card", card: stored, at: 1 };
    useChat.setState({ id: "c1", namespace: "team-alerts", turns: [turn] });
    // The read is held until the person has moved on.
    let refuse: (e: unknown) => void = () => {};
    vi.mocked(namespaceWorklist).mockImplementationOnce(() => new Promise((_, reject) => (refuse = reject)));
    render(<InsightsHarness />);
    const card = await screen.findByTestId("assistant-card");
    const again = within(card).getByRole("button", { name: "Read again" });
    await waitFor(() => expect(again).not.toHaveAttribute("aria-disabled"));
    await userEvent.click(again);
    const starter = screen.getByRole("button", { name: STARTER });
    act(() => starter.focus());
    await act(async () => refuse(new ApiError({ status: 404, code: "UNKNOWN_OP" })));
    await waitFor(() => expect(within(card).queryByRole("button", { name: "Read again" })).toBeNull());
    expect(starter).toHaveFocus();
  });

  it("a failed read says so in the card, which offers another read", async () => {
    vi.mocked(namespaceWorklist).mockRejectedValueOnce(new Error("upstream timed out"));
    render(<InsightsHarness />);
    await userEvent.click(await screen.findByRole("button", { name: STARTER }));
    const line = await screen.findByTestId("assistant-card-refused");
    expect(line).toHaveTextContent("Couldn't read the worklist");
    expect(line).toHaveAttribute("role", "alert");
    await userEvent.click(screen.getByRole("button", { name: "Read again" }));
    await waitFor(() => expect(namespaceWorklist).toHaveBeenCalledTimes(2));
    expect(await screen.findByRole("heading", { name: "Conflicts" })).toBeInTheDocument();
  });
});
