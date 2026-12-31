import { cleanup, render, screen, waitFor, within } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { DecisionConfirmation, MemoryDetail, MyNamespaceEntry, WhoAmI } from "../api";
import { CURRENT_LABEL, compareLabel, versionLabel } from "../lib/pastTimeWords";
import { useStore } from "../lib/state";
import { resetNamespaceRoleCache } from "../lib/namespaceRole";
import { PER_ITEM_BADGE, PER_ITEM_TIP } from "./DecisionTrust";
import { MemoryInspector } from "./MemoryInspector";

// A decision in the drawer: where it came from beside its type, who said its outcome under
// the value, and the banner of a decision whose source document was removed. A server a
// release behind sends none of these fields, and the drawer shows none of them.

const BANNER = /Source gone: the document this decision was mined from was removed/;
const DECISION: MemoryDetail = {
  found: true,
  memory_id: "01234567-89ab-4ccc-8ddd-eeeeeeeeeeee",
  value: "Ship the beta on Friday.",
  memory_type: "decision",
  confidence: 0.9,
  version: 3,
  pinned: false,
  created_at: "2026-11-03T15:00:00Z",
  updated_at: "2026-11-03T15:00:00Z",
  tags: [],
  status: "active",
  agent: "loom-decisions",
  origin: "meeting",
  check_flags: [],
  quote: {
    text: "We ship the beta on Friday.",
    turn_id: 4,
    speaker: "Ben",
    offset_start_ms: 754_000,
    offset_end_ms: 760_000,
    said_at: "2026-11-03T14:12:00Z",
    permalink: "",
    recording_file: 1,
    recording_files: 1,
    offset_text: "12:34 into the recording",
    link: "https://zoom.us/rec/share/abc",
    link_kind: "recording",
    time_precision: "turn",
    section_window: "",
  },
  source_gone: false,
};

const REVIEW = {
  review_id: "r1",
  action: "confirm",
  via: "decision.review",
  actor: "human:ana@acme.com",
  at: "2026-11-03T15:10:00Z",
  participant: true,
  fields: [],
  before: null,
  after: null,
  reason: "",
  note: "",
  withdraws: "",
};

vi.mock("./Toast", async (importOriginal) => ({
  ...(await importOriginal<typeof import("./Toast")>()),
  toast: vi.fn(),
  toastError: vi.fn(),
  ToastViewport: () => null,
}));

vi.mock("../api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../api")>();
  return {
    ...actual,
    getMemory: vi.fn(async () => DECISION),
    getMemoryById: vi.fn(async () => ({ found: true, reviews: [REVIEW] })),
    memoryHistory: vi.fn(async () => ({ rows: [] })),
    memoryRelated: vi.fn(async () => ({ results: [] })),
    memoryLineage: vi.fn(async () => ({ steps: [] })),
    getProvenance: vi.fn(async () => ({ found: false })),
    listMemories: vi.fn(async () => ({ entries: [], total: 0 })),
    conflictKeys: vi.fn(async (): Promise<string[]> => []),
    listMine: vi.fn(async () => []),
  };
});
import { getMemory, getMemoryById, memoryHistory } from "../api";
vi.mock("../api/decisionReview", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api/decisionReview")>()),
  reviewDecision: vi.fn(),
}));
import { reviewDecision } from "../api/decisionReview";

const member: MyNamespaceEntry = {
  namespace: "team",
  role: "writer",
  status: "active",
  visibility: "private",
  description: "",
  joined_at: null,
  is_new: false,
};
const person: WhoAmI = {
  authenticated: true,
  subject: "o@example.com",
  org: "dev",
  roles: ["USER"],
  namespaces: ["team"],
};
const identity = { org: "dev", namespace: "team", agent: "loom-ui" };
// Two memory versions of the decision, newest first, as History lists them.
const memoryVersion = (version: number, written_at: string) => ({
  version,
  version_text: String(version),
  value: "Ship the beta on Friday.",
  created_at: "2026-11-03T15:00:00Z",
  written_at,
  tombstoned_at: null,
  redacted_at: null,
  source_trace: "",
});
const MEMORY_VERSIONS = [memoryVersion(4, "2026-11-04T09:00:00Z"), memoryVersion(3, "2026-11-03T15:00:00Z")];
const decisionVersion = (memory_versions: string[]) => ({
  version_id: "v1",
  said_at: "2026-11-03 14:12:00",
  current: true,
  superseded: false,
  statement: "Ship the beta on Friday.",
  changed_by: "worker:knowledge-source-sync",
  lineage: [],
  memory_versions,
  source_gone: false,
});
const UNCONFIRMED: DecisionConfirmation = {
  state: "unconfirmed",
  by: [],
  process_checked: false,
  stale_review: false,
  needs_evidence: false,
  marked_wrong: null,
};

function open() {
  render(<MemoryInspector identity={identity} memoryKey="beta-date" onClose={() => {}} onChanged={() => {}} />);
  return screen.findByText("Ship the beta on Friday.");
}

describe("MemoryInspector decision trust", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    resetNamespaceRoleCache();
    vi.mocked(getMemory).mockResolvedValue(DECISION);
    useStore.setState({
      authed: true,
      whoami: person,
      myNamespaces: [member],
      identity,
      inspectedMemoryKey: "beta-date",
    });
  });
  afterEach(() => {
    cleanup();
    // The drawer keeps its open sections for the session.
    sessionStorage.clear();
    useStore.setState({ whoami: null, myNamespaces: null, identity: null, inspectedMemoryKey: null });
    window.history.replaceState(null, "", "/");
  });

  it("shows where a decision came from and who said it", async () => {
    await open();
    expect(screen.getByText("From a meeting transcript")).toBeInTheDocument();
    expect(screen.getByText("Said by Ben · 12:34 into the recording · Nov 3, 2026, 14:12 UTC")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Open recording" })).toHaveAccessibleDescription("then go to 12:34");
    expect(screen.queryByText(BANNER)).toBeNull();
  });

  // Fails when a decision only its item's list admits reads like one every reader of the
  // namespace reads, or says so by colour alone.
  it("badges a per-item decision in words, with the tooltip that says who reads it", async () => {
    vi.mocked(getMemory).mockResolvedValue({ ...DECISION, access: "per_item" });
    await open();
    const badge = screen.getByText(PER_ITEM_BADGE).closest<HTMLElement>("[role=note]");
    expect(badge).not.toBeNull();
    badge?.focus();
    expect(await screen.findByRole("tooltip")).toHaveTextContent(PER_ITEM_TIP);
    cleanup();
    vi.mocked(getMemory).mockResolvedValue(DECISION);
    await open();
    expect(screen.queryByText(PER_ITEM_BADGE)).toBeNull();
  });

  it("marks the quote's flagged words and lists its check flags under it", async () => {
    vi.mocked(getMemory).mockResolvedValue({
      ...DECISION,
      check_flags: [
        {
          category: "name",
          text: "Friday",
          field: "quote",
          quote_index: 0,
          char_start: 20,
          char_end: 26,
          offset_ms: 754_000,
          said_at: "2026-11-03T14:12:00Z",
          suggestion: "",
          reviewed: false,
          recording_file: 1,
          offset_text: "12:34 into the recording",
        },
      ],
    });
    await open();
    expect(screen.getByText("We ship the beta on", { exact: false })).toBeInTheDocument();
    const chip = screen.getByRole("button", { name: "Friday · name · 12:34 into the recording" });
    const wrapper = chip.getAttribute("aria-describedby") ?? "";
    expect(wrapper).toMatch(new RegExp(`^flag-${DECISION.memory_id}`));
    expect(document.getElementById(wrapper)?.textContent).toBe("Friday (check flag: name)");
  });

  it("shows the banner of a decision whose source is gone", async () => {
    vi.mocked(getMemory).mockResolvedValue({ ...DECISION, source_gone: true });
    await open();
    expect(screen.getByText(BANNER)).toBeInTheDocument();
  });

  // Fails when a decision its remaining sources are stating again shows no reason for its
  // empty text, or loses the quote of the source that still supports it.
  it("says a decision is being updated from its remaining sources, with their quote", async () => {
    vi.mocked(getMemory).mockResolvedValue({ ...DECISION, value: "", rederiving: true });
    render(<MemoryInspector identity={identity} memoryKey="beta-date" onClose={() => {}} onChanged={() => {}} />);
    expect(
      await screen.findByText(/one of this decision's versions came from\. Being updated from its remaining sources/),
    ).toBeInTheDocument();
    expect(screen.getByText("Said by Ben · 12:34 into the recording · Nov 3, 2026, 14:12 UTC")).toBeInTheDocument();
    expect(screen.queryByText(BANNER)).toBeNull();
  });

  it("labels the decision's confirmation and reads its review history when opened", async () => {
    vi.mocked(getMemory).mockResolvedValue({
      ...DECISION,
      confirmation: {
        state: "confirmed",
        by: [{ actor: "human:ana@acme.com", at: "2026-11-03T15:10:00Z", participant: true }],
        process_checked: false,
        stale_review: false,
        needs_evidence: false,
        marked_wrong: null,
      },
    });
    await open();
    expect(screen.getByText("Confirmed by ana@acme.com (participant)")).toBeInTheDocument();
    expect(getMemoryById).not.toHaveBeenCalled();
    await userEvent.click(screen.getByRole("button", { name: "Review history" }));
    expect(getMemoryById).toHaveBeenCalledWith("dev", DECISION.memory_id, {
      include_reviews: true,
      omit_high_value: true,
    });
    expect(await screen.findByText(/ana@acme.com \(participant\) ·/)).toBeInTheDocument();
  });

  // Fails if the drawer's link opens the page's queue for a decision of another namespace,
  // where its key matches nothing.
  it("links an unconfirmed decision to the Review queue of the drawer's namespace", async () => {
    vi.mocked(getMemory).mockResolvedValue({ ...DECISION, confirmation: UNCONFIRMED });
    const ops = { ...identity, namespace: "ops" };
    render(<MemoryInspector identity={ops} memoryKey="beta-date" onClose={() => {}} onChanged={() => {}} />);
    const link = await screen.findByRole("link", {
      name: "Unconfirmed · from a meeting: review it in the Review queue",
    });
    const href = new URL(link.getAttribute("href") ?? "", "http://x");
    expect(href.pathname).toBe("/admin/review_queue");
    expect(Object.fromEntries(href.searchParams)).toEqual({ namespace: "ops", tab: "meetings_chat", key: "beta-date" });
    await userEvent.click(link);
    expect(useStore.getState().identity).toEqual(ops);
    expect(useStore.getState().view).toBe("admin:review_queue");
    expect(window.location.pathname + window.location.search).toBe(
      "/admin/review_queue?namespace=ops&tab=meetings_chat&key=beta-date",
    );
  });

  // The queue lists a decision only with its meeting still there: a link would open an
  // empty list.
  it("labels a source-gone unconfirmed decision with no link to the Review queue", async () => {
    vi.mocked(getMemory).mockResolvedValue({ ...DECISION, source_gone: true, confirmation: UNCONFIRMED });
    await open();
    expect(screen.getByText("Unconfirmed · from a meeting")).toBeInTheDocument();
    expect(
      screen.queryByRole("link", { name: "Unconfirmed · from a meeting: review it in the Review queue" }),
    ).toBeNull();
  });

  it("reads the people fields and a pending revision from its one memory.get read, and accepts it", async () => {
    const sha = "d".repeat(64);
    vi.mocked(getMemory).mockResolvedValue({
      ...DECISION,
      content_sha256: sha,
      confirmation: { ...UNCONFIRMED, state: "confirmed" },
      owner: "Ben",
      owner_basis: "stated",
      decision_maker: "Ana",
      decision_maker_basis: "reviewed",
      review_actions: ["accept", "decline"],
      review_refusals: {},
      review_refusal_text: {},
      review_kinds: ["proposed_revision"],
      proposed_revision: {
        proposed_revision_id: "pr1",
        base_record_id: "rec1",
        said_at: "2026-11-05T10:00:00Z",
        source: { title: "Beta sync", origin: "meeting", link: "" },
        quotes: [],
        changes: [{ field: "due", current: "2026-11-07", proposed: "2026-11-10" }],
      },
    });
    vi.mocked(reviewDecision).mockResolvedValue({} as Awaited<ReturnType<typeof reviewDecision>>);
    await open();
    expect(screen.getByText("“Ben”")).toBeInTheDocument();
    expect(screen.getByText("From a quote")).toBeInTheDocument();
    expect(screen.getByText("Confirmed by a person")).toBeInTheDocument();
    expect(screen.getByText("Proposed revision from Beta sync, said Nov 5, 2026")).toBeInTheDocument();
    // A confirmed decision with a pending revision waits: its label links to the queue.
    expect(screen.getByRole("link", { name: /review it in the Review queue/ })).toBeInTheDocument();
    // The revision came with the decision: no second read. The accept reads it again.
    expect(getMemory).toHaveBeenCalledTimes(1);
    await userEvent.click(screen.getByRole("button", { name: "Accept…" }));
    const dialog = await screen.findByRole("dialog", { name: "Accept the proposed revision" });
    await userEvent.click(within(dialog).getByRole("button", { name: "Accept" }));
    await waitFor(() =>
      expect(reviewDecision).toHaveBeenCalledWith({ org: "dev", namespace: "team" }, DECISION.memory_id, "accept", {
        ifMatch: sha,
        proposedRevisionId: "pr1",
      }),
    );
    expect(getMemoryById).not.toHaveBeenCalled();
  });

  it("says the people fields went unread in their place", async () => {
    vi.mocked(getMemory).mockResolvedValue({
      ...DECISION,
      degraded: ["decision_trust: people_unread (TimeoutError)"],
    });
    await open();
    expect(
      screen.getByText("Couldn't read who decided, who owns this decision and when it's due."),
    ).toBeInTheDocument();
  });

  it("lists the decision's versions first inside its one History section", async () => {
    vi.mocked(memoryHistory).mockResolvedValueOnce({
      rows: MEMORY_VERSIONS,
      decision_versions: [decisionVersion(["3"])],
    });
    await open();
    await userEvent.click(screen.getByRole("button", { name: "History" }));
    const versions = await screen.findByRole("heading", { name: "Versions by said time" });
    const memory = screen.getByRole("heading", { name: "Memory versions" });
    expect(versions.compareDocumentPosition(memory) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(screen.getByText("One version so far.")).toBeInTheDocument();
    expect(screen.getByText("Mined by Loom")).toBeInTheDocument();
    // One History section, its name with its count of memory versions.
    expect(screen.getAllByRole("button", { name: /^History/ })).toHaveLength(1);
    // The link names the memory version as its row below is labelled: by when it was written.
    const label = versionLabel({ written_at: "2026-11-03T15:00:00Z" }, false);
    expect(screen.getByRole("button", { name: `Memory version of ${label}` })).toBeInTheDocument();
    expect(screen.getAllByText(label).length).toBeGreaterThan(0);
  });

  // Fails if a link leaves the focus on itself: the current row's button is disabled and
  // takes none.
  it("moves the focus to the memory version's row in History, the current row too", async () => {
    vi.mocked(memoryHistory).mockResolvedValueOnce({
      rows: MEMORY_VERSIONS,
      decision_versions: [decisionVersion(["4", "3"])],
    });
    await open();
    await userEvent.click(screen.getByRole("button", { name: "History" }));
    // The focused row holds that version's Compare box.
    const focusedRow = () => within(document.activeElement as HTMLElement);
    const label = versionLabel({ written_at: "2026-11-03T15:00:00Z" }, false);
    await userEvent.click(await screen.findByRole("button", { name: `Memory version of ${label}` }));
    expect(focusedRow().getByRole("checkbox", { name: compareLabel(label) })).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Current memory version" }));
    expect(focusedRow().getByRole("checkbox", { name: compareLabel(CURRENT_LABEL) })).toBeInTheDocument();
    expect(focusedRow().queryByRole("checkbox", { name: compareLabel(label) })).toBeNull();
  });

  it("shows no decision versions, and no line that says none were recorded, when the read names none", async () => {
    vi.mocked(memoryHistory).mockResolvedValueOnce({ rows: [] });
    await open();
    await userEvent.click(screen.getByRole("button", { name: "History" }));
    await screen.findByText("Only this version.");
    expect(screen.queryByRole("heading", { name: "Versions by said time" })).toBeNull();
    expect(screen.queryByRole("heading", { name: "Memory versions" })).toBeNull();
  });

  it("shows none of them from a server a release behind", async () => {
    const { origin: _o, check_flags: _c, quote: _q, source_gone: _s, ...behind } = DECISION;
    vi.mocked(getMemory).mockResolvedValue(behind);
    await open();
    expect(screen.queryByText("From a meeting transcript")).toBeNull();
    expect(screen.queryByText(/Said by/)).toBeNull();
    expect(screen.queryByText(BANNER)).toBeNull();
  });
});
