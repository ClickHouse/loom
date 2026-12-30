import { act, cleanup, render, screen, waitFor, within } from "../../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { DecisionCheckFlag } from "../../api";
import { reviewDecision, type ReviewResult } from "../../api/decisionReview";
import { readDecisionForReview } from "../../api/decisions";
import type { WorklistEntry } from "../../api/assistant";
import {
  listDecisionEntries,
  listReviewQueue,
  type OrphanedPurge,
  purgeOrphanedDecisions,
  type ReviewQueuePage,
} from "../../api/reviewQueue";
import { toast } from "../../components/Toast";
import { ApiError } from "../../lib/errors";
import { axeViolations } from "../../test/axe";
import { SENSITIVE_LABEL } from "../../lib/format";
import { urlParam, useStore } from "../../lib/state";
import { queueRow } from "../../test/reviewQueue";
import { COPY_LINK, REOPEN } from "../../components/DecisionReviewActions";
import {
  ACTIONS_UNREAD,
  DiscussionReviewPanel,
  DiscussionReviewTab,
  MARKED_CAPTION,
  MEETINGS_UNAVAILABLE,
  MINE_CHIP,
  NONE_IN_PART,
  NO_REVIEWER_LABEL,
  SHOW_OWNER_LEFT,
  SHOW_UNADMITTED,
  entriesWait,
  moreOwnersLine,
  noReviewerLine,
  ownerLeftLine,
  returnedLine,
  showAllLabel,
  unadmittedLine,
} from "./DiscussionReview";
import { ORPHANS_CASCADE_OFF, ORPHANS_CHANGED, ORPHANS_NONE_LEFT, ORPHANS_TITLE } from "./OrphanedDecisions";

// The Decisions tab's list. These fail when a filter is applied here instead of sent (the
// server's page, count and cursor would disagree with what shows), when a link's item or
// decision is read inside the window, when an empty state names the wrong origin, when a
// row's quote loses its check-flag marks, its dimmed turns or its recording file, when a row
// does not show what it waits for, when refusals render as one disabled button each, or when
// a failed read shows as an empty queue.

vi.mock("../../api/reviewQueue", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api/reviewQueue")>()),
  listReviewQueue: vi.fn(),
  listDecisionEntries: vi.fn(async () => NO_ENTRIES),
  purgeOrphanedDecisions: vi.fn(),
}));
vi.mock("../../api/decisionReview", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api/decisionReview")>()),
  reviewDecision: vi.fn(),
}));
vi.mock("../../api/decisions", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api/decisions")>()),
  readDecisionForReview: vi.fn(),
}));
vi.mock("../../components/Toast", () => ({ toast: vi.fn(), toastError: vi.fn() }));

const WAIT = { timeout: 5000 };
// Hoisted with the mock that answers it.
const { NO_ENTRIES } = vi.hoisted(() => ({ NO_ENTRIES: { entries: [], more: 0 } }));
const PAGE: ReviewQueuePage = { rows: [], total: 0, participant_items: 0, older_total: 0, next_cursor: "" };

const flag = (over: Partial<DecisionCheckFlag> = {}): DecisionCheckFlag => ({
  category: "number",
  text: "18",
  field: "quote",
  quote_index: 0,
  char_start: 30,
  char_end: 32,
  offset_ms: null,
  said_at: null,
  suggestion: "",
  reviewed: false,
  ...over,
});

const row = queueRow;
type QueueRow = ReturnType<typeof queueRow>;

const entry = (over: Partial<WorklistEntry>): WorklistEntry => ({
  kind: "decision_owner_inactive",
  target_kind: "memory",
  target_key: "decision:1",
  agent: "loom-decisions",
  ref: "m-1",
  revision: null,
  state: "open",
  label: "Dana Lee",
  waiting_since: "2026-11-01 00:00:00",
  ...over,
});

const answered = (page: Partial<ReviewQueuePage>) => vi.mocked(listReviewQueue).mockResolvedValue({ ...PAGE, ...page });
const sent = (n = -1) => {
  const calls = vi.mocked(listReviewQueue).mock.calls;
  return calls[n < 0 ? calls.length + n : n][1];
};

function show(probe = { total: 0, participant_items: 0 }, onReviewed?: () => void) {
  render(<DiscussionReviewPanel probe={probe} onReviewed={onReviewed} />);
}

/** A promise and the function that settles it. */
function deferred<T>(): { promise: Promise<T>; resolve: (v: T) => void } {
  let resolve: (v: T) => void = () => {};
  const promise = new Promise<T>((r) => {
    resolve = r;
  });
  return { promise, resolve };
}

describe("DiscussionReviewPanel", () => {
  beforeEach(() => {
    vi.mocked(listReviewQueue).mockReset();
    vi.mocked(listDecisionEntries).mockReset();
    vi.mocked(listDecisionEntries).mockResolvedValue(NO_ENTRIES);
    answered({});
    act(() => {
      useStore.setState({ identity: { org: "acme", namespace: "ns-a", agent: "loom-ui" }, reviewWork: {} });
    });
    window.history.replaceState(null, "", "/admin/review_queue?tab=meetings_chat");
  });
  afterEach(() => cleanup());

  it("a decision's key from the address is sent as memory_key at every date", async () => {
    window.history.replaceState(null, "", "/admin/review_queue?tab=meetings_chat&key=decision%3A1");
    answered({ rows: [row()] });
    show();
    await screen.findByText("Roll out payments in Rusk at 18%", {}, WAIT);
    expect(sent()).toMatchObject({ memoryKey: "decision:1", windowDays: 0 });
    expect(sent().participantMine).toBeFalsy();
    expect(screen.getByText("One decision")).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Show every decision" }));
    await waitFor(() => expect(sent().memoryKey).toBeUndefined(), WAIT);
    expect(urlParam("key")).toBeNull();
  });

  it("a decision opened by its key offers every decision of its meeting, at every date", async () => {
    window.history.replaceState(null, "", "/admin/review_queue?tab=meetings_chat&key=decision%3A1");
    answered({ rows: [row()] });
    show();
    const all = await screen.findByRole("button", { name: "Show all from Weekly planning" }, WAIT);
    answered({ rows: [row(), row({ memory_id: "m-2", outcome: "Ship on Friday" })] });
    await userEvent.click(all);
    await screen.findByText("Ship on Friday", {}, WAIT);
    expect(sent()).toMatchObject({ sourceUri: "zoom://weekly", windowDays: 0 });
    expect(sent().memoryKey).toBeUndefined();
    expect(urlParam("key")).toBeNull();
    expect(screen.getByText("One meeting: Weekly planning")).toBeInTheDocument();
    // A list of the meeting offers it no more.
    expect(screen.queryByRole("button", { name: /Show all from/ })).toBeNull();
  });

  it("a meeting's uri from the address is sent as source_uri at every date", async () => {
    window.history.replaceState(null, "", "/admin/review_queue?tab=meetings_chat&source_uri=zoom%3A%2F%2Fweekly");
    answered({ rows: [row()] });
    show();
    expect(await screen.findByText("One meeting: Weekly planning", {}, WAIT)).toBeInTheDocument();
    expect(sent()).toMatchObject({ sourceUri: "zoom://weekly", windowDays: 0 });
  });

  it("the origin control sends one origin, and the older chip every date", async () => {
    show();
    await screen.findByText("No decisions wait for review.", {}, WAIT);
    expect(sent().origin).toBeUndefined();
    for (const [chip, origin, line] of [
      ["Chat", "chat", "No chat decisions wait for review."],
      ["Email", "email", "No email decisions wait for review."],
      ["Issues", "issue", "No issue decisions wait for review."],
      ["Documents", "document", "No document decisions wait for review."],
    ] as const) {
      await userEvent.click(screen.getByRole("button", { name: chip }));
      await screen.findByText(line, {}, WAIT);
      expect(sent().origin).toBe(origin);
    }
    await userEvent.click(screen.getByRole("button", { name: "All" }));
    await screen.findByText("No decisions wait for review.", {}, WAIT);
    expect(sent().origin).toBeUndefined();
    await userEvent.click(screen.getByRole("button", { name: "Meetings" }));
    await screen.findByText("No meeting decisions wait for review.", {}, WAIT);
    expect(sent().origin).toBe("meeting");
    expect(sent().windowDays).toBeUndefined();
    await userEvent.click(screen.getByRole("button", { name: "Include older than 30 days" }));
    await waitFor(() => expect(sent().windowDays).toBe(0), WAIT);
  });

  it.each([
    ["All", "Nothing you took part in, own or confirmed. 12 others wait."],
    ["Meetings", "Nothing from meetings you attended, own or confirmed. 12 others wait."],
    ["Chat", "Nothing from conversations you took part in, own or confirmed. 12 others wait."],
    ["Email", "Nothing from email threads you took part in, own or confirmed. 12 others wait."],
    ["Issues", "Nothing from issues you took part in, own or confirmed. 12 others wait."],
    ["Documents", "Nothing from documents you own or confirmed. 12 others wait."],
  ])("with the participant filter on and nothing of theirs, %s says so and counts the others", async (origin, line) => {
    show({ total: 14, participant_items: 2 });
    await screen.findByText("Nothing you took part in, own or confirmed. 12 others wait.", {}, WAIT);
    expect(sent().participantMine).toBe(true);
    await userEvent.click(screen.getByRole("button", { name: origin }));
    await screen.findByText(line, {}, WAIT);
    await userEvent.click(screen.getByRole("button", { name: "Show all" }));
    await waitFor(() => expect(sent().participantMine).toBe(false), WAIT);
  });

  it("an empty window says how many older decisions wait and shows them", async () => {
    answered({ older_total: 214 });
    show();
    await screen.findByText("None from the last 30 days. 214 older decisions wait.", {}, WAIT);
    answered({ rows: [row()] });
    await userEvent.click(screen.getByRole("button", { name: "Show older" }));
    await screen.findByText("Roll out payments in Rusk at 18%", {}, WAIT);
    expect(sent().windowDays).toBe(0);
  });

  it("a row shows its item, quote, marks, dimmed turns, recording file and UTC time", async () => {
    answered({
      rows: [
        row({
          check_flags: [
            flag({ offset_text: "0:05 into recording 2 of 2", recording_file: 2 }),
            flag({ category: "name", text: "Russia", char_start: 20, char_end: 26 }),
            flag({ category: "term_near", text: "Russia", char_start: 20, char_end: 26, suggestion: "Rusk" }),
            flag({
              category: "term",
              text: "Rollout",
              field: "outcome",
              quote_index: null,
              char_start: 0,
              char_end: 4,
            }),
          ],
        }),
      ],
    });
    show();
    const item = await screen.findByRole("listitem", {}, WAIT);
    expect(within(item).getByText("From a meeting transcript")).toBeInTheDocument();
    expect(within(item).getByText("Weekly planning")).toBeInTheDocument();
    // Each chip names its span's mark; the outcome's term, whose words the quote lacks, names none.
    const described = (chip: HTMLElement) => item.querySelector(`[id="${chip.getAttribute("aria-describedby")}"]`);
    const number = within(item).getByRole("button", { name: "18 · number · 0:05 into recording 2 of 2" });
    expect(described(number)?.textContent).toBe("18 (check flag: number)");
    expect(number).toHaveAccessibleDescription(/check flag: number/);
    const name = within(item).getByRole("button", { name: "Russia · name · may be 'Rusk'" });
    expect(described(name)?.textContent).toBe("Russia (check flag: name, may be Rusk)");
    expect(item.querySelectorAll("[id^='flag-m-1']")).toHaveLength(2);
    expect(within(item).getByRole("button", { name: "Rollout · term" })).not.toHaveAttribute("aria-describedby");
    expect(await axeViolations(item)).toEqual([]);
    const before = within(item).getByText("Ana Ruiz: Where do we start?");
    expect(before.className).toContain("text-text-muted");
    expect(before.className).not.toContain("opacity");
    // The quote's line and the number chip both say where to listen.
    expect(within(item).getAllByText(/0:05 into recording 2 of 2/)).toHaveLength(2);
    expect(within(item).getByRole("button", { name: "Open recording" })).toBeInTheDocument();
    expect(within(item).getByText("(Nov 3, 2026, 14:00 UTC)", { exact: false })).toHaveClass("sr-only");
  });

  it("a sensitive decision opens in its drawer, and offers no review that names its text", async () => {
    const open = "This decision is sensitive, so the list leaves out its text. Open the decision to review it.";
    const quote = queueRow().quote;
    answered({
      rows: [
        row({
          sensitivity: "high",
          outcome: "",
          scenario: "",
          content_sha256: "",
          quote: quote && { ...quote, text: "", turn_before: "", turn_after: "" },
          review_actions: [],
          review_refusals: { confirm: "sensitive" },
          review_refusal_text: { confirm: open },
        }),
      ],
    });
    const inspect = vi.fn();
    act(() => useStore.setState({ inspect }));
    show();
    await userEvent.click(await screen.findByRole("button", { name: SENSITIVE_LABEL }, WAIT));
    expect(inspect).toHaveBeenCalledWith("decision:1", { namespace: "ns-a" });
    expect(screen.getByText(open)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Confirm" })).toBeNull();
    // Its quote says who said it and when, with no words to quote.
    const item = screen.getByRole("listitem");
    expect(within(item).getByText(/^Said by Ben · 0:05 into recording 2 of 2/)).toBeInTheDocument();
    expect(item.querySelector("blockquote")).toBeNull();
  });

  it("a review made in the list reads it again, and tells the tab to count again", async () => {
    vi.mocked(reviewDecision).mockResolvedValue({ changed: true, actor: "human:ana@acme.com" } as ReviewResult);
    answered({ rows: [row()] });
    const onReviewed = vi.fn();
    show({ total: 1, participant_items: 1 }, onReviewed);
    await userEvent.click(await screen.findByRole("button", { name: "Confirm" }, WAIT));
    await waitFor(() => expect(onReviewed).toHaveBeenCalledTimes(1), WAIT);
    expect(vi.mocked(reviewDecision).mock.calls[0][3]).toMatchObject({ ifMatch: "a".repeat(64) });
    await waitFor(() => expect(vi.mocked(listReviewQueue)).toHaveBeenCalledTimes(2), WAIT);
  });

  it("a later page read for the list before a filter changed is dropped", async () => {
    answered({ rows: [row()], next_cursor: "c1" });
    show();
    await screen.findByText("Roll out payments in Rusk at 18%", {}, WAIT);
    const stale = deferred<ReviewQueuePage>();
    vi.mocked(listReviewQueue).mockReturnValueOnce(stale.promise);
    await userEvent.click(screen.getByRole("button", { name: "Load more" }));
    answered({ rows: [row({ memory_id: "m-3", outcome: "Hire two engineers" })], next_cursor: "c9" });
    await userEvent.click(screen.getByRole("button", { name: "With check flags" }));
    await screen.findByText("Hire two engineers", {}, WAIT);
    await act(async () => {
      stale.resolve({ ...PAGE, rows: [row({ memory_id: "m-2", outcome: "Ship on Friday" })], next_cursor: "c2" });
    });
    expect(screen.queryByText("Ship on Friday")).toBeNull();
    // The next page is the new list's, read with its own cursor.
    answered({ rows: [] });
    await userEvent.click(screen.getByRole("button", { name: "Load more" }));
    await waitFor(() => expect(sent()).toMatchObject({ cursor: "c9", hasCheckFlags: true }), WAIT);
  });

  it("Marked wrong lists every meeting, so a meeting's filter goes with it", async () => {
    window.history.replaceState(null, "", "/admin/review_queue?tab=meetings_chat&source_uri=zoom%3A%2F%2Fweekly");
    answered({ rows: [row()] });
    show();
    await screen.findByText("One meeting: Weekly planning", {}, WAIT);
    answered({});
    await userEvent.click(screen.getByRole("button", { name: "Marked wrong" }));
    await screen.findByText("No decision is marked wrong.", {}, WAIT);
    expect(sent()).toMatchObject({ markedWrong: true });
    expect(sent().sourceUri).toBeUndefined();
    expect(urlParam("source_uri")).toBeNull();
    expect(screen.queryByText(/One meeting/)).toBeNull();
  });

  it("refusals are one line of the server's sentences, never a disabled button each", async () => {
    const fixing = "Editing or marking a decision wrong needs write access to this namespace.";
    answered({
      rows: [
        row({
          review_actions: [],
          review_refusals: { confirm: "not_participant", correct: "writer_required", reject: "writer_required" },
          review_refusal_text: {
            confirm: "You aren't on this meeting's attendee list as ana@acme.com.",
            correct: fixing,
            reject: fixing,
          },
        }),
      ],
    });
    show();
    expect(
      await screen.findByText(`You aren't on this meeting's attendee list as ana@acme.com. ${fixing}`, {}, WAIT),
    ).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Confirm" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Mark as wrong…" })).toBeNull();
    // Someone who may not edit sends the decision to someone who can.
    expect(screen.getByRole("button", { name: COPY_LINK })).toBeInTheDocument();
  });

  it("Show more quotes reads that row alone, and Load more keeps the list's cursor", async () => {
    answered({ rows: [row({ more_quotes_count: 3 })], next_cursor: "c1" });
    show();
    const more = await screen.findByRole("button", { name: "Show 3 more quotes" }, WAIT);
    const quote = { ...row().quote!, text: "Ana: and Lisbon after." };
    answered({ rows: [row({ more_quotes: [quote] })] });
    await userEvent.click(more);
    await screen.findByText("Ana: and Lisbon after.", {}, WAIT);
    expect(sent()).toEqual({ memoryKey: "decision:1", includeQuotes: true, limit: 1, windowDays: 0 });
    answered({ rows: [row({ memory_id: "m-2", outcome: "Ship on Friday" })] });
    await userEvent.click(screen.getByRole("button", { name: "Load more" }));
    await screen.findByText("Ship on Friday", {}, WAIT);
    expect(sent()).toMatchObject({ cursor: "c1", limit: 20 });
    expect(sent().includeQuotes).toBeUndefined();
  });

  it("hides Show more quotes at none, and says one quote in the singular", async () => {
    answered({ rows: [row({ more_quotes_count: 1 }), row({ memory_id: "m-2" })] });
    show();
    expect(await screen.findByRole("button", { name: "Show 1 more quote" }, WAIT)).toBeInTheDocument();
    expect(screen.getAllByRole("button", { name: /more quote/ })).toHaveLength(1);
  });

  it("the Marked wrong view lists marks with their marker, and says when none stands", async () => {
    answered({});
    show();
    await screen.findByText("No decisions wait for review.", {}, WAIT);
    const mark = { actor: "human:cy@acme.com", at: "2026-11-05T10:00:00Z" };
    answered({
      rows: [
        row({
          confirmation: { ...row().confirmation, marked_wrong: mark },
          review_actions: ["withdraw"],
          caller_review: "reject",
        }),
      ],
    });
    await userEvent.click(screen.getByRole("button", { name: "Marked wrong" }));
    await screen.findByText(/Marked wrong by cy@acme.com/, {}, WAIT);
    expect(screen.getByText(MARKED_CAPTION)).toBeInTheDocument();
    // The mark's withdraw reopens the decision.
    expect(screen.getByRole("button", { name: REOPEN })).toBeInTheDocument();
    expect(sent()).toMatchObject({ markedWrong: true });
    expect(sent().participantMine).toBeUndefined();
    answered({});
    await userEvent.click(screen.getByRole("button", { name: "Meetings" }));
    expect(await screen.findByText("No meeting decision is marked wrong.", {}, WAIT)).toBeInTheDocument();
  });

  it.each(["roles_unread", "rederiving_unread"])("says when the actions went unread after %s", async (reason) => {
    answered({ rows: [row({ review_actions: [] })], degraded: [`decision_trust: ${reason}`] });
    show();
    expect(await screen.findByText(ACTIONS_UNREAD, {}, WAIT)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Retry checks" })).toBeInTheDocument();
  });

  it("can retry a missing owner check while keeping a readable decision", async () => {
    answered({ rows: [row()], degraded: ["decision_trust: owners_unread (TimeoutError)"] });
    show();
    await screen.findByText(row().outcome, {}, WAIT);
    const retry = screen.getByRole("button", { name: "Retry checks" });
    expect(screen.queryByText(ACTIONS_UNREAD)).toBeNull();
    answered({ rows: [row()] });
    await userEvent.click(retry);
    await waitFor(() => expect(screen.queryByRole("alert")).toBeNull(), WAIT);
    expect(screen.getByText(row().outcome)).toBeInTheDocument();
  });

  it("names an item by what it is when its title cannot be read, for every origin", () => {
    const untitled = (origin: QueueRow["origin"]) => showAllLabel(row({ origin, item: { ...row().item, title: "" } }));
    expect(untitled("chat")).toBe("Show all from this conversation");
    expect(untitled("email")).toBe("Show all from this email thread");
    expect(untitled("issue")).toBe("Show all from this issue thread");
    expect(untitled("document")).toBe("Show all from this document");
  });

  it("pins an item by its origin's words", async () => {
    window.history.replaceState(null, "", "/admin/review_queue?tab=meetings_chat&source_uri=mail%3A%2F%2Ft1");
    answered({ rows: [row({ origin: "email", item: { ...row().item, title: "Launch plan" } })] });
    show();
    expect(await screen.findByText("One email thread: Launch plan", {}, WAIT)).toBeInTheDocument();
  });

  it("offers the mine chip in the same words for every origin", async () => {
    show({ total: 3, participant_items: 1 });
    expect(await screen.findByRole("button", { name: MINE_CHIP }, WAIT)).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Email" }));
    expect(screen.getByRole("button", { name: MINE_CHIP })).toBeInTheDocument();
  });

  it("can retry a failed check inside the private owner filter", async () => {
    window.history.replaceState(null, "", "/admin/review_queue?tab=meetings_chat&kind=owner_unadmitted");
    answered({ degraded: ["decision_people: owners_unjudged (TimeoutError)"] });
    show();
    const retry = await screen.findByRole("button", { name: "Retry checks" }, WAIT);
    const none = "No private decisions have an owner who lost access.";
    expect(screen.queryByText(none)).toBeNull();
    answered({});
    await userEvent.click(retry);
    await screen.findByText(none, {}, WAIT);
    expect(sent().kind).toBe("owner_unadmitted");
    expect(listDecisionEntries).not.toHaveBeenCalled();
  });

  it("retries a failed ownership check without suggesting the queue is empty", async () => {
    vi.mocked(listDecisionEntries).mockRejectedValueOnce(new Error("offline"));
    show();
    const retry = await screen.findByRole("button", { name: "Retry checks" }, WAIT);
    expect(await screen.findByRole("alert", {}, WAIT)).toHaveTextContent(
      "Some ownership and access checks are unavailable.",
    );
    expect(screen.queryByText("No decisions wait for review.")).toBeNull();
    vi.mocked(listDecisionEntries).mockResolvedValueOnce({ entries: [entry({ open_count: 1 })], more: 0 });
    await userEvent.click(retry);
    expect(await screen.findByRole("button", { name: SHOW_OWNER_LEFT }, WAIT)).toBeInTheDocument();
    expect(listDecisionEntries).toHaveBeenLastCalledWith(expect.anything(), {
      fresh: true,
      signal: expect.any(AbortSignal),
    });
    expect(screen.queryByRole("alert")).toBeNull();
    expect(screen.queryByText("No decisions wait for review.")).toBeNull();
  });

  it.each([
    ["Show older", 0, { older_total: 2 }, "2 older decisions wait."],
    ["Show all", 2, {}, "12 others wait."],
  ] as const)("keeps %s when a separate owner check fails", async (label, mine, page, line) => {
    vi.mocked(listDecisionEntries).mockRejectedValueOnce(new Error("offline"));
    answered(page);
    show({ total: mine ? 14 : 0, participant_items: mine });
    await screen.findByRole("button", { name: "Retry checks" }, WAIT);
    expect(screen.getByText(line)).toBeInTheDocument();
    expect(screen.queryByText(/None from the last|Nothing you took part in|No decisions wait/)).toBeNull();
    answered({ rows: [row()] });
    await userEvent.click(screen.getByRole("button", { name: label }));
    await screen.findByText("Roll out payments in Rusk at 18%", {}, WAIT);
    if (mine) expect(sent().participantMine).toBe(false);
    else expect(sent().windowDays).toBe(0);
  });

  it("keeps the next page and retry option together if the role check fails", async () => {
    answered({ degraded: ["decision_trust: roles_unread"], next_cursor: "more" });
    show();
    await screen.findByText(NONE_IN_PART, {}, WAIT);
    expect(screen.getByRole("button", { name: "Retry checks" })).toBeInTheDocument();
    expect(screen.queryByText(ACTIONS_UNREAD)).toBeNull();
    answered({ rows: [row()] });
    await userEvent.click(screen.getByRole("button", { name: "Load more" }));
    await screen.findByText("Roll out payments in Rusk at 18%", {}, WAIT);
    expect(sent().cursor).toBe("more");
  });

  it.each(["decision_trust: item_facts_unread", "decision_people: person_unread"])(
    "withholds a claim of no participation after %s",
    async (reason) => {
      answered({ degraded: [reason + " (TimeoutError)"] });
      show({ total: 1, participant_items: 1 });
      await waitFor(() => expect(listReviewQueue).toHaveBeenCalledTimes(1));
      expect(sent().participantMine).toBe(true);
      expect(screen.queryByText("Nothing you took part in, own or confirmed.")).toBeNull();
      answered({ rows: [row()] });
      await userEvent.click(screen.getByRole("button", { name: "Retry checks" }));
      await screen.findByText(row().outcome, {}, WAIT);
      expect(screen.queryByRole("alert")).toBeNull();
    },
  );

  it.each([false, true])(
    "reports decisions over the review limit without offering a retry, other rows %s",
    async (more) => {
      answered({ rows: more ? [row()] : [], degraded: ["decision_trust: review_records_over_cap"] });
      show();
      await screen.findByText(/too many review records/, {}, WAIT);
      expect(screen.queryByText("No decisions wait for review.")).toBeNull();
      expect(screen.queryByRole("button", { name: "Retry checks" })).toBeNull();
      if (more) expect(screen.getByText(row().outcome)).toBeInTheDocument();
    },
  );

  it("keeps a readable row when Loom cannot match a person", async () => {
    answered({ rows: [row()], degraded: ["decision_people: person_unread (TimeoutError)"] });
    show();
    await screen.findByText(row().outcome, {}, WAIT);
    expect(screen.getByText(/names or contact details/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Retry checks" })).toBeInTheDocument();
    expect(screen.queryByText(ACTIONS_UNREAD)).toBeNull();
  });

  it("rechecks every loaded page with fresh cursors before clearing a partial result", async () => {
    const later = row({ memory_id: "m-2", outcome: "Hire two engineers" });
    answered({ rows: [row()], next_cursor: "first" });
    show();
    await screen.findByText(row().outcome, {}, WAIT);
    answered({ rows: [later], degraded: ["decision_trust: roles_unread"], next_cursor: "old" });
    await userEvent.click(await screen.findByRole("button", { name: "Load more" }, WAIT));
    await screen.findByText(later.outcome, {}, WAIT);
    const page = deferred<ReviewQueuePage>();
    vi.mocked(listReviewQueue)
      .mockResolvedValueOnce({ ...PAGE, rows: [row()], next_cursor: "fresh" })
      .mockReturnValueOnce(page.promise);
    await userEvent.click(screen.getByRole("button", { name: "Retry checks" }));
    await waitFor(() => expect(sent().cursor).toBe("fresh"));
    expect(screen.getByText(later.outcome)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Retry checks" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Load more" })).toBeDisabled();
    await act(async () => {
      page.resolve({ ...PAGE, rows: [{ ...later, outcome: "Hire three engineers" }], next_cursor: "last" });
    });
    await screen.findByText("Hire three engineers", {}, WAIT);
    expect(screen.queryByText(later.outcome)).toBeNull();
    expect(screen.getByText(row().outcome)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Retry checks" })).toBeNull();
    answered({});
    await userEvent.click(screen.getByRole("button", { name: "Load more" }));
    expect(sent().cursor).toBe("last");
  });

  it("keeps verified owners and the warning while refreshing an incomplete worklist", async () => {
    vi.mocked(listDecisionEntries).mockResolvedValueOnce({
      entries: [entry({ open_count: 1 })],
      more: 0,
      unavailable: true,
    });
    show();
    await screen.findByRole("button", { name: SHOW_OWNER_LEFT }, WAIT);
    const waiting = deferred<Awaited<ReturnType<typeof listDecisionEntries>>>();
    vi.mocked(listDecisionEntries).mockReturnValueOnce(waiting.promise);
    const retry = screen.getByRole("button", { name: "Retry checks" });
    await userEvent.click(retry);
    expect(screen.getByRole("button", { name: SHOW_OWNER_LEFT })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Retry checks" })).toBeDisabled();
    await act(async () => waiting.resolve(NO_ENTRIES));
    await screen.findByText("No decisions wait for review.", {}, WAIT);
    expect(screen.queryByRole("button", { name: SHOW_OWNER_LEFT })).toBeNull();
    expect(screen.queryByRole("button", { name: "Retry checks" })).toBeNull();
  });

  it.each([503, 403])("handles a worklist retry returning %s", async (status) => {
    vi.mocked(listDecisionEntries).mockResolvedValueOnce({
      entries: [entry({ open_count: 1 })],
      more: 0,
      unavailable: true,
    });
    show();
    await screen.findByRole("button", { name: SHOW_OWNER_LEFT }, WAIT);
    vi.mocked(listDecisionEntries).mockRejectedValueOnce(
      new ApiError({
        status,
        code: status === 503 ? "UNAVAILABLE" : "AUTH_INSUFFICIENT",
        message: "failed",
      }),
    );
    await userEvent.click(screen.getByRole("button", { name: "Retry checks" }));
    await waitFor(() => expect(listDecisionEntries).toHaveBeenCalledTimes(2));
    await waitFor(() => expect(screen.getByRole("button", { name: "Retry checks" })).toBeEnabled());
    expect(!!screen.queryByRole("button", { name: SHOW_OWNER_LEFT })).toBe(status === 503);
    expect(screen.queryByText("No decisions wait for review.")).toBeNull();
  });

  it.each([
    ["Load more", 403],
    ["Retry checks", 401],
    ["Retry checks", 403],
    ["Load more", 503],
    ["Retry checks", 503],
  ] as const)("handles %s returning %s after a private page", async (label, status) => {
    vi.mocked(listDecisionEntries).mockResolvedValue({ entries: [entry({ open_count: 2 })], more: 0 });
    answered({ rows: [row()], next_cursor: "next", no_reviewer_count: 1, degraded: ["decision_trust: roles_unread"] });
    show();
    await screen.findByText(row().outcome, {}, WAIT);
    expect(screen.getByRole("button", { name: SHOW_OWNER_LEFT })).toBeInTheDocument();
    vi.mocked(listReviewQueue).mockRejectedValueOnce(
      new ApiError({ status, code: status === 503 ? "UNAVAILABLE" : "AUTH_INSUFFICIENT", message: "refused" }),
    );
    await userEvent.click(screen.getByRole("button", { name: label }));
    await waitFor(() => expect(listReviewQueue).toHaveBeenCalledTimes(2));
    if (status === 503) {
      expect(screen.getByText(row().outcome)).toBeInTheDocument();
      expect(screen.getByRole("button", { name: label })).toBeEnabled();
      return;
    }
    const retry = await screen.findByRole("button", { name: "Retry" }, WAIT);
    expect(screen.queryByText(row().outcome)).toBeNull();
    expect(screen.queryByRole("button", { name: SHOW_OWNER_LEFT })).toBeNull();
    expect(screen.queryByText(/1 private decision/)).toBeNull();
    expect(screen.queryByRole("button", { name: "Load more" })).toBeNull();
    answered({});
    vi.mocked(listDecisionEntries).mockResolvedValue(NO_ENTRIES);
    await userEvent.click(retry);
    await screen.findByText("No decisions wait for review.", {}, WAIT);
    expect(sent().cursor).toBeUndefined();
    expect(screen.queryByRole("button", { name: SHOW_OWNER_LEFT })).toBeNull();
  });

  it("discards a later page retry when the filters change", async () => {
    answered({ rows: [row()], next_cursor: "c1" });
    show();
    await screen.findByText(row().outcome, {}, WAIT);
    answered({ degraded: ["decision_people: owners_unjudged (TimeoutError)"] });
    await userEvent.click(await screen.findByRole("button", { name: "Load more" }, WAIT));
    const page = deferred<ReviewQueuePage>();
    vi.mocked(listReviewQueue)
      .mockResolvedValueOnce({ ...PAGE, rows: [row()], next_cursor: "c2" })
      .mockReturnValueOnce(page.promise);
    await userEvent.click(await screen.findByRole("button", { name: "Retry checks" }, WAIT));
    await waitFor(() => expect(sent().cursor).toBe("c2"));
    answered({ rows: [row({ memory_id: "m-3", outcome: "New filter" })] });
    await userEvent.click(screen.getByRole("button", { name: "With check flags" }));
    await screen.findByText("New filter", {}, WAIT);
    await act(async () => {
      page.resolve({ ...PAGE, rows: [row({ memory_id: "m-2", outcome: "Old result" })] });
    });
    expect(screen.getByText("New filter")).toBeInTheDocument();
    expect(screen.queryByText("Old result")).toBeNull();
    expect(screen.queryByText(row().outcome)).toBeNull();
  });

  it("keeps the readable owners and decisions when another check fails", async () => {
    answered({ rows: [row()] });
    vi.mocked(listDecisionEntries).mockResolvedValueOnce({
      entries: [entry({ open_count: 1 })],
      more: 0,
      unavailable: true,
    });
    show();
    await screen.findByRole("button", { name: SHOW_OWNER_LEFT }, WAIT);
    expect(await screen.findByText(row().outcome, {}, WAIT)).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Retry checks" }));
    await waitFor(() => expect(screen.queryByRole("alert")).toBeNull(), WAIT);
    expect(screen.getByText(row().outcome)).toBeInTheDocument();
    expect(listReviewQueue).toHaveBeenCalledTimes(1);
  });

  it("keeps the namespace count separate from a narrower view", async () => {
    answered({ no_reviewer_count: 1 });
    show();
    await screen.findByText(noReviewerLine(1), {}, WAIT);
    await userEvent.click(screen.getByRole("button", { name: "Chat" }));
    expect(await screen.findByText("No decisions match these filters.", {}, WAIT)).toBeInTheDocument();
    expect(screen.getByText(noReviewerLine(1))).toBeInTheDocument();
  });

  it("lists the people who left with open decisions, and filters to their decisions", async () => {
    vi.mocked(listDecisionEntries).mockResolvedValue({
      entries: [entry({ label: "Dana Lee", open_count: 3 })],
      more: 0,
    });
    show({ total: 3, participant_items: 1 });
    expect(
      await screen.findByText("Dana Lee left. 3 open decisions they own need a new owner.", {}, WAIT),
    ).toBeInTheDocument();
    expect(listDecisionEntries).toHaveBeenCalledWith(
      { org: "acme", namespace: "ns-a", agent: "loom-ui" },
      {
        fresh: false,
        signal: expect.any(AbortSignal),
      },
    );
    // A row is shown as its first kind: an unconfirmed decision whose owner left still names
    // its owner, and Edit and confirm… opens on Owner.
    vi.mocked(readDecisionForReview).mockResolvedValue({
      version_text: "1152921504606846977",
      review_record_version: "1152921504606846991",
      outcome: "Roll out payments in Rusk at 18%",
      reasoning: "",
      alternatives: [],
      decision_maker: "",
      owner: "Dana Lee",
    });
    answered({
      rows: [
        row({
          kind: "unconfirmed",
          kinds: ["unconfirmed", "owner_inactive"],
          owner: "Dana Lee",
          review_actions: ["correct"],
        }),
      ],
    });
    await userEvent.click(screen.getByRole("button", { name: SHOW_OWNER_LEFT }));
    await screen.findByText("Owner left: Dana Lee", {}, WAIT);
    await userEvent.click(screen.getByRole("button", { name: "Edit and confirm…" }));
    await waitFor(() => expect(screen.getByLabelText("Owner")).toHaveFocus(), WAIT);
    await userEvent.click(screen.getByRole("button", { name: "Cancel" }));
    // Every departed owner's decisions, whoever took part in them.
    expect(sent()).toMatchObject({ kind: "owner_inactive", participantMine: false });
    expect(urlParam("kind")).toBe("owner_inactive");
    // The filter is a removable chip; the entries leave while it holds.
    expect(screen.getByText("Owner left")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: SHOW_OWNER_LEFT })).toBeNull();
    answered({});
    await userEvent.click(screen.getByRole("button", { name: "Show every decision that waits" }));
    await waitFor(() => expect(sent().kind).toBeUndefined(), WAIT);
    expect(urlParam("kind")).toBeNull();
  });

  it("counts the people past the list's limit", async () => {
    vi.mocked(listDecisionEntries).mockResolvedValue({
      entries: [entry({ label: "Dana Lee", open_count: 3 })],
      more: 4,
    });
    show();
    expect(await screen.findByText(moreOwnersLine(4), {}, WAIT)).toBeInTheDocument();
    expect(moreOwnersLine(1)).toBe("1 more person who left owns open decisions.");
  });

  it.each([
    [
      "counts none",
      {
        counts: {
          decision_owner_inactive: { n: 0, capped: false, settleRole: "writer" },
          decision_orphaned: { n: 0, capped: false, settleRole: "admin" },
          decision_owner_unadmitted: { n: 0, capped: false, settleRole: "writer" },
        },
      },
    ],
    [
      "hides them from the caller's role",
      { counts: {}, hidden: ["decision_owner_inactive", "decision_orphaned", "decision_owner_unadmitted"] },
    ],
    [
      "counts no owner and hides the orphaned decisions",
      {
        counts: {
          decision_owner_inactive: { n: 0, capped: false, settleRole: "writer" },
          decision_owner_unadmitted: { n: 0, capped: false, settleRole: "writer" },
        },
        hidden: ["decision_orphaned"],
      },
    ],
  ])("reads no entries when the Review queue's count %s", async (_when, work) => {
    act(() => {
      useStore.setState({ reviewWork: { "acme/ns-a": { hidden: [], unknown: [], ...work } } });
    });
    show();
    await screen.findByText("No decisions wait for review.", {}, WAIT);
    expect(listDecisionEntries).not.toHaveBeenCalled();
  });

  // Fails if the entries, a worklist read of every kind, are read for a list they do not head.
  it.each([
    ["under a kind filter", "&kind=owner_inactive", false, "No open decisions have an owner who left."],
    ["for one pinned decision", "&key=decision%3A1", false, "No decisions match these filters."],
    ["for one item", "&source_uri=zoom%3A%2F%2Fweekly", false, "No decisions match these filters."],
    ["on Marked wrong", "", true, "No decision is marked wrong."],
  ])("reads no entries %s", async (_when, query, marked, empty) => {
    window.history.replaceState(null, "", `/admin/review_queue?tab=meetings_chat${query}`);
    render(<DiscussionReviewPanel probe={{ total: 0, participant_items: 0 }} marked={marked} />);
    await screen.findByText(empty, {}, WAIT);
    expect(listDecisionEntries).not.toHaveBeenCalled();
  });

  it("reads the entries while the count says some wait, or is not known", () => {
    const counted = (n: number, capped = false, orphaned = 0, unadmitted = 0) => ({
      counts: {
        decision_owner_inactive: { n, capped, settleRole: "writer" },
        decision_orphaned: { n: orphaned, capped: false, settleRole: "admin" },
        decision_owner_unadmitted: { n: unadmitted, capped: false, settleRole: "writer" },
      },
      hidden: [],
      unknown: [],
    });
    expect(entriesWait(counted(2))).toBe(true);
    expect(entriesWait(counted(0, true))).toBe(true);
    expect(entriesWait(counted(0, false, 1))).toBe(true);
    expect(entriesWait(counted(0, false, 0, 1))).toBe(true);
    expect(entriesWait({ ...counted(0), counts: {}, unknown: ["decision_owner_inactive", "decision_orphaned"] })).toBe(
      true,
    );
    expect(entriesWait("failed")).toBe(true);
    expect(entriesWait(undefined)).toBe(true);
    expect(entriesWait(counted(0))).toBe(false);
  });

  it("words an entry's count, one or none", () => {
    expect(ownerLeftLine(entry({ label: "Dana Lee", open_count: 1 }))).toBe(
      "Dana Lee left. 1 open decision they own needs a new owner.",
    );
    expect(ownerLeftLine(entry({ label: "Dana Lee" }))).toBe(
      "Dana Lee left. Open decisions they own need a new owner.",
    );
  });

  // Fails if the private decisions whose owner lost access are not counted above the list,
  // or their filter does not list them, each naming the owner with Edit and confirm… on Owner.
  it("lists the private decisions whose owner lost access under their filter", async () => {
    vi.mocked(listDecisionEntries).mockResolvedValue({
      entries: [entry({ kind: "decision_owner_unadmitted", target_key: "", ref: "", label: "", open_count: 2 })],
      more: 0,
    });
    show({ total: 3, participant_items: 1 });
    expect(
      await screen.findByText("2 private decisions have an owner who can no longer read them.", {}, WAIT),
    ).toBeInTheDocument();
    // The collection's entry is not a person who left.
    expect(screen.queryByRole("button", { name: SHOW_OWNER_LEFT })).toBeNull();
    vi.mocked(readDecisionForReview).mockResolvedValue({
      version_text: "1152921504606846977",
      review_record_version: "1152921504606846991",
      outcome: "Roll out payments in Rusk at 18%",
      reasoning: "",
      alternatives: [],
      decision_maker: "",
      owner: "Dana Lee",
    });
    answered({
      rows: [
        row({
          kind: "owner_unadmitted",
          kinds: ["owner_unadmitted"],
          owner: "Dana Lee",
          access: "per_item",
          review_actions: ["correct"],
        }),
      ],
    });
    await userEvent.click(screen.getByRole("button", { name: SHOW_UNADMITTED }));
    await screen.findByText("Dana Lee can no longer read this decision.", {}, WAIT);
    expect(sent()).toMatchObject({ kind: "owner_unadmitted", participantMine: false });
    expect(urlParam("kind")).toBe("owner_unadmitted");
    expect(screen.getByText("Owner lost access")).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Edit and confirm…" }));
    await waitFor(() => expect(screen.getByLabelText("Owner")).toHaveFocus(), WAIT);
  });

  it("words the count of decisions whose owner lost access, one, none or a floor", () => {
    const unadmitted = (open_count?: number) => entry({ kind: "decision_owner_unadmitted", label: "", open_count });
    expect(unadmittedLine(unadmitted(1))).toBe("1 private decision has an owner who can no longer read it.");
    expect(unadmittedLine(unadmitted())).toBe("Private decisions have an owner who can no longer read them.");
    expect(unadmittedLine({ ...unadmitted(7), state: "capped" })).toBe(
      "At least 7 private decisions have an owner who can no longer read them.",
    );
    expect(unadmittedLine({ ...unadmitted(1), state: "capped" })).toBe(
      "At least 1 private decision has an owner who can no longer read it.",
    );
  });

  // Fails if an admin is not told of the private decisions no one may review, which the
  // default view leaves out, or is told a floor as an exact count, or a decision no one may
  // review is shown without its label.
  it("shows admins how many private decisions have no eligible reviewer", async () => {
    answered({ rows: [row()], no_reviewer_count: 3 });
    show();
    expect(
      await screen.findByText(
        "3 private decisions have no eligible reviewer. This count includes all dates and sources. Check that a namespace writer, an admin or a verified participant in the original discussion can read both the source item and the namespace.",
        {},
        WAIT,
      ),
    ).toBeInTheDocument();
    expect(noReviewerLine(1)).toBe(
      "1 private decision has no eligible reviewer. This count includes all dates and sources. Check that a namespace writer, an admin or a verified participant in the original discussion can read both the source item and the namespace.",
    );
    cleanup();
    answered({ rows: [row()], no_reviewer_count: 4, no_reviewer_capped: true });
    show();
    expect(
      await screen.findByText(
        "At least 4 private decisions have no eligible reviewer. This count includes all dates and sources. Check that a namespace writer, an admin or a verified participant in the original discussion can read both the source item and the namespace.",
        {},
        WAIT,
      ),
    ).toBeInTheDocument();
    cleanup();
    window.history.replaceState(null, "", "/admin/review_queue?tab=meetings_chat&key=decision%3A1");
    answered({
      rows: [row({ review_actions: [], review_refusals: { confirm: "no_reviewer", correct: "no_reviewer" } })],
    });
    show();
    expect(await screen.findByText(NO_REVIEWER_LABEL, {}, WAIT)).toBeInTheDocument();
  });

  it("sends the kind filter from the address and says when nothing matches", async () => {
    window.history.replaceState(null, "", "/admin/review_queue?tab=meetings_chat&kind=owner_inactive");
    show({ total: 3, participant_items: 1 });
    expect(await screen.findByText("No open decisions have an owner who left.", {}, WAIT)).toBeInTheDocument();
    expect(sent()).toMatchObject({ kind: "owner_inactive", participantMine: false });
  });

  // Fails if an empty page with a next one says nothing waits: a page whose reads of
  // private decisions admitted none can end before the rows that do.
  it("an empty page with a next one says none is in this part, under any kind, with Load more", async () => {
    window.history.replaceState(null, "", "/admin/review_queue?tab=meetings_chat&kind=owner_unadmitted");
    answered({ next_cursor: "c1" });
    show();
    expect(await screen.findByText(NONE_IN_PART, {}, WAIT)).toBeInTheDocument();
    expect(screen.queryByText("No private decisions have an owner who lost access.")).toBeNull();
    answered({ rows: [row()] });
    await userEvent.click(screen.getByRole("button", { name: "Load more" }));
    expect(await screen.findByText(row().outcome, {}, WAIT)).toBeInTheDocument();
    expect(screen.queryByText(NONE_IN_PART)).toBeNull();
    expect(sent()).toMatchObject({ kind: "owner_unadmitted", cursor: "c1" });
  });

  it("reads the entries again, fresh, after a review", async () => {
    vi.mocked(reviewDecision).mockResolvedValue({} as ReviewResult);
    answered({ rows: [row()] });
    show();
    await userEvent.click(await screen.findByRole("button", { name: "Confirm" }, WAIT));
    await waitFor(
      () =>
        expect(listDecisionEntries).toHaveBeenLastCalledWith(expect.anything(), {
          fresh: true,
          signal: expect.any(AbortSignal),
        }),
      WAIT,
    );
  });

  it("shows a proposed revision's changes before Accept…, and a lead's unconfirmed person", async () => {
    answered({
      rows: [
        row({
          kind: "proposed_revision",
          kinds: ["proposed_revision", "people_lead"],
          review_actions: ["accept", "decline", "confirm"],
          owner: "Ben",
          owner_basis: "asserted",
          proposed_revision: {
            proposed_revision_id: "pr1",
            base_record_id: "rec1",
            said_at: "2026-11-05T10:00:00Z",
            source: { title: "Pricing sync", origin: "meeting", link: "" },
            quotes: [],
            changes: [{ field: "outcome", current: "Roll out at 18%", proposed: "Roll out at 20%" }],
          },
        }),
      ],
    });
    show();
    expect(
      await screen.findByText("Proposed revision from Pricing sync, said Nov 5, 2026", {}, WAIT),
    ).toBeInTheDocument();
    expect(screen.getByRole("cell", { name: "Roll out at 20%" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Accept…" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Decline…" })).toBeInTheDocument();
    expect(screen.getByText("Owner not confirmed")).toBeInTheDocument();
  });

  // Fails when a version a narrowing re-derived does not say who confirmed it, tells
  // another writer it was theirs, or is shown on a row that no longer waits for it.
  it("says a returned version was re-derived, to the person who confirmed it and to others", async () => {
    expect(returnedLine({ confirmed_by: "human:ana@acme.com", by_you: true })).toBe(
      "A version you confirmed was re-derived from the collection's other sources. Your confirmed text moved to a decision only its document's readers see.",
    );
    expect(returnedLine({ confirmed_by: "human:ana@acme.com", by_you: false })).toBe(
      "A version ana@acme.com confirmed was re-derived from the collection's other sources. The confirmed text moved to a decision only its document's readers see.",
    );
    expect(returnedLine({ confirmed_by: "", by_you: false })).toBe(
      "A kept version was re-derived from the collection's other sources. The kept text moved to a decision only its document's readers see.",
    );
    const returned = { confirmed_by: "human:ana@acme.com", by_you: false };
    answered({
      rows: [
        row({ kind: "returned", kinds: ["returned", "unconfirmed"], returned }),
        row({ memory_id: "m-2", memory_key: "decision:2", kinds: ["unconfirmed"], returned }),
      ],
    });
    show();
    expect(await screen.findAllByText(/was re-derived from the collection's other sources/, {}, WAIT)).toHaveLength(1);
  });

  it("names a sensitive revision's fields alone, with the served sentence in place of its actions", async () => {
    const open = "Open the decision to read and accept its proposed revision.";
    answered({
      rows: [
        row({
          sensitivity: "high",
          content_sha256: "",
          outcome: "",
          kind: "proposed_revision",
          kinds: ["proposed_revision"],
          review_actions: ["decline"],
          review_refusals: { accept: "sensitive", confirm: "sensitive" },
          review_refusal_text: { accept: open, confirm: open },
          proposed_revision: {
            proposed_revision_id: "pr1",
            base_record_id: "rec1",
            said_at: "2026-11-05T10:00:00Z",
            source: { title: "Pricing sync", origin: "meeting", link: "" },
            quotes: [],
            changes: [{ field: "outcome", current: "", proposed: "" }],
          },
        }),
      ],
    });
    show();
    expect(await screen.findByRole("rowheader", { name: "Outcome" }, WAIT)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Accept…" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Decline…" })).toBeNull();
    expect(screen.getAllByText(open)).toHaveLength(1);
    expect(screen.getByRole("button", { name: SENSITIVE_LABEL })).toBeInTheDocument();
  });

  it("a failed read is an error with Retry, never an empty queue", async () => {
    vi.mocked(listReviewQueue).mockRejectedValueOnce(new ApiError({ status: 503, code: "UNAVAILABLE", message: "x" }));
    show();
    expect(await screen.findByText("Couldn't load the decisions that wait for review", {}, WAIT)).toBeInTheDocument();
    expect(screen.queryByText("No decisions wait for review.")).toBeNull();
    await userEvent.click(screen.getByRole("button", { name: "Retry" }));
    await screen.findByText("No decisions wait for review.", {}, WAIT);
  });
});

// The collection's orphaned decisions: one entry for an admin, and the Delete dialog that
// counts them, then hands the counted set to the background delete. These fail when the
// dialog deletes without a count, deletes a set that changed since, says it deleted what it
// handed over to nobody, offers Delete where no cascade runs, or names a source.
describe("the orphaned decisions", () => {
  const orphaned = (over: Partial<WorklistEntry> = {}): WorklistEntry =>
    entry({
      kind: "decision_orphaned",
      target_key: "",
      agent: "-",
      ref: "",
      state: "open",
      label: "Orphaned decisions",
      open_count: 3,
      ...over,
    });
  const counted = (over: Partial<OrphanedPurge> = {}): OrphanedPurge => ({
    count: 3,
    capped: false,
    preview_sha256: "a".repeat(64),
    queued: 0,
    ...over,
  });
  const refusal = (reason: string) =>
    new ApiError({ status: 409, code: "PRECONDITION_FAILED", message: reason, detail: { reason } });
  const dialog = () => screen.findByRole("dialog", { name: ORPHANS_TITLE }, WAIT);
  const LINE = "3 decisions can't be served to anyone: the item each came from is no longer listed.";

  beforeEach(() => {
    vi.mocked(listReviewQueue).mockReset();
    vi.mocked(listDecisionEntries).mockReset();
    vi.mocked(purgeOrphanedDecisions).mockReset();
    vi.mocked(toast).mockReset();
    vi.mocked(listDecisionEntries).mockResolvedValue({ entries: [orphaned()], more: 0 });
    answered({});
    act(() => {
      useStore.setState({ identity: { org: "acme", namespace: "ns-a", agent: "loom-ui" }, reviewWork: {} });
    });
    window.history.replaceState(null, "", "/admin/review_queue?tab=meetings_chat");
  });
  afterEach(() => cleanup());

  it("shows the entry's count, a floor when capped, apart from the people who left", async () => {
    vi.mocked(listDecisionEntries).mockResolvedValue({
      entries: [entry({ label: "Dana Lee", open_count: 2 }), orphaned()],
      more: 0,
    });
    show();
    expect(await screen.findByText(LINE, {}, WAIT)).toBeInTheDocument();
    expect(screen.getByText("Dana Lee left. 2 open decisions they own need a new owner.")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Delete…" })).toBeInTheDocument();
    cleanup();
    vi.mocked(listDecisionEntries).mockResolvedValue({
      entries: [orphaned({ state: "capped", open_count: 10_000 })],
      more: 0,
    });
    show();
    expect(
      await screen.findByText(
        "More than 10,000 decisions can't be served to anyone: the item each came from is no longer listed.",
        {},
        WAIT,
      ),
    ).toBeInTheDocument();
  });

  it("counts them first, deletes the counted set, and reads the worklist again", async () => {
    const onReviewed = vi.fn();
    vi.mocked(purgeOrphanedDecisions)
      .mockResolvedValueOnce(counted())
      .mockResolvedValueOnce(counted({ queued: 2 }));
    show(undefined, onReviewed);
    await userEvent.click(await screen.findByRole("button", { name: "Delete…" }, WAIT));
    const asked = await dialog();
    expect(
      await within(asked).findByText("Delete 3 decisions that no one can read? This cannot be undone.", {}, WAIT),
    ).toBeInTheDocument();
    expect(purgeOrphanedDecisions).toHaveBeenLastCalledWith({ org: "acme", namespace: "ns-a", agent: "loom-ui" });
    expect(asked.textContent).not.toMatch(/source/i);
    await userEvent.click(within(asked).getByRole("button", { name: "Delete" }));
    await waitFor(() => expect(toast).toHaveBeenCalledTimes(1), WAIT);
    expect(purgeOrphanedDecisions).toHaveBeenLastCalledWith(expect.anything(), "a".repeat(64));
    expect(toast).toHaveBeenCalledWith(
      "Deleting 2 orphaned decisions; they are removed in the background. 1 changed and was left; delete again.",
      "ok",
    );
    expect(screen.queryByRole("dialog", { name: ORPHANS_TITLE })).toBeNull();
    await waitFor(
      () =>
        expect(listDecisionEntries).toHaveBeenLastCalledWith(expect.anything(), {
          fresh: true,
          signal: expect.any(AbortSignal),
        }),
      WAIT,
    );
    expect(onReviewed).toHaveBeenCalled();
  });

  it("asks for the first 10,000 when the count is capped", async () => {
    vi.mocked(purgeOrphanedDecisions).mockResolvedValueOnce(counted({ count: 10_000, capped: true }));
    show();
    await userEvent.click(await screen.findByRole("button", { name: "Delete…" }, WAIT));
    expect(
      await within(await dialog()).findByText(
        "Delete the first 10,000 decisions that no one can read? This cannot be undone; delete again for the rest.",
        {},
        WAIT,
      ),
    ).toBeInTheDocument();
  });

  it.each([
    ["a set that changed since the count", () => Promise.reject(refusal("preview_changed"))],
    ["an answer that handed none over", () => Promise.resolve(counted({ queued: 0 }))],
  ])("counts again after %s, with no toast", async (_when, answer) => {
    vi.mocked(purgeOrphanedDecisions)
      .mockResolvedValueOnce(counted())
      .mockImplementationOnce(answer)
      .mockResolvedValueOnce(counted({ count: 2, preview_sha256: "b".repeat(64) }));
    show();
    await userEvent.click(await screen.findByRole("button", { name: "Delete…" }, WAIT));
    const asked = await dialog();
    await userEvent.click(await within(asked).findByRole("button", { name: "Delete" }, WAIT));
    expect(await within(asked).findByText(ORPHANS_CHANGED, {}, WAIT)).toBeInTheDocument();
    expect(
      await within(asked).findByText("Delete 2 decisions that no one can read? This cannot be undone.", {}, WAIT),
    ).toBeInTheDocument();
    expect(purgeOrphanedDecisions).toHaveBeenCalledTimes(3);
    expect(vi.mocked(purgeOrphanedDecisions).mock.calls[2]).toHaveLength(1);
    expect(toast).not.toHaveBeenCalled();
  });

  it("says where no cascade runs, with Close and no Delete", async () => {
    vi.mocked(purgeOrphanedDecisions).mockRejectedValueOnce(refusal("cascade_off"));
    show();
    await userEvent.click(await screen.findByRole("button", { name: "Delete…" }, WAIT));
    const asked = await dialog();
    expect(await within(asked).findByText(ORPHANS_CASCADE_OFF, {}, WAIT)).toBeInTheDocument();
    expect(within(asked).queryByRole("button", { name: "Delete" })).toBeNull();
    expect(within(asked).queryByText(/that no one can read/)).toBeNull();
    const closes = within(asked).getAllByRole("button", { name: "Close" });
    await userEvent.click(closes[closes.length - 1]);
    await waitFor(() => expect(screen.queryByRole("dialog", { name: ORPHANS_TITLE })).toBeNull(), WAIT);
  });

  it("says none are left and reads the worklist again when the count finds none", async () => {
    vi.mocked(purgeOrphanedDecisions).mockResolvedValueOnce(counted({ count: 0, preview_sha256: "" }));
    show();
    await userEvent.click(await screen.findByRole("button", { name: "Delete…" }, WAIT));
    const asked = await dialog();
    expect(await within(asked).findByText(ORPHANS_NONE_LEFT, {}, WAIT)).toBeInTheDocument();
    expect(within(asked).queryByRole("button", { name: "Delete" })).toBeNull();
    expect(listDecisionEntries).toHaveBeenCalledTimes(1);
    vi.mocked(listDecisionEntries).mockResolvedValue(NO_ENTRIES);
    const closes = within(asked).getAllByRole("button", { name: "Close" });
    await userEvent.click(closes[closes.length - 1]);
    await waitFor(
      () =>
        expect(listDecisionEntries).toHaveBeenLastCalledWith(expect.anything(), {
          fresh: true,
          signal: expect.any(AbortSignal),
        }),
      WAIT,
    );
    await waitFor(() => expect(screen.queryByText(LINE)).toBeNull(), WAIT);
  });
});

// Fails when the tab opens with the participant filter off for a caller who took part, or
// shows a fleet mid-upgrade as a failed list.
describe("DiscussionReviewTab", () => {
  beforeEach(() => {
    vi.mocked(listReviewQueue).mockReset();
    vi.mocked(listDecisionEntries).mockReset().mockResolvedValue(NO_ENTRIES);
    act(() => {
      useStore.setState({ identity: { org: "acme", namespace: "ns-a", agent: "loom-ui" } });
    });
  });
  afterEach(() => cleanup());

  it.each([
    [
      { no_reviewer_count: 1 },
      "1 private decision has no eligible reviewer. This count includes all dates and sources. Check that a namespace writer, an admin or a verified participant in the original discussion can read both the source item and the namespace.",
    ],
    [{ older_total: 1 }, "None from the last 30 days. 1 older decision waits."],
    [{ next_cursor: "more" }, NONE_IN_PART],
  ] as const)("keeps Waiting open from Browse when the first page has %o", async (page, line) => {
    window.history.replaceState(null, "", "/admin/review_queue?tab=meetings_chat");
    vi.mocked(listDecisionEntries).mockResolvedValue(NO_ENTRIES);
    vi.mocked(listReviewQueue).mockImplementation(async (_id, f) => (f.markedWrong ? PAGE : { ...PAGE, ...page }));
    render(<DiscussionReviewTab marked />);
    await screen.findByText(line, {}, WAIT);
    expect(sent().markedWrong).toBeFalsy();
    expect(screen.queryByText("No decisions wait for review.")).toBeNull();
    await userEvent.click(screen.getByRole("button", { name: "Marked wrong" }));
    await screen.findByText("No decision is marked wrong.", {}, WAIT);
    expect(sent().markedWrong).toBe(true);
  });

  it.each([
    "decision_trust: reviewers_unread",
    "decision_trust: roles_unread (TimeoutError)",
    "decision_people: person_unread",
  ])("keeps Waiting open and retries an incomplete count for %s", async (reason) => {
    window.history.replaceState(null, "", "/admin/review_queue?tab=meetings_chat");
    vi.mocked(listDecisionEntries).mockResolvedValue(NO_ENTRIES);
    vi.mocked(listReviewQueue)
      .mockResolvedValueOnce({ ...PAGE, degraded: [reason] })
      .mockResolvedValue(PAGE);
    render(<DiscussionReviewTab marked />);
    const retry = await screen.findByRole("button", { name: "Retry checks" }, WAIT);
    expect(sent().markedWrong).toBeFalsy();
    expect(screen.queryByText("No decisions wait for review.")).toBeNull();
    await userEvent.click(retry);
    await screen.findByText("No decisions wait for review.", {}, WAIT);
    expect(vi.mocked(listReviewQueue).mock.calls.filter(([, f]) => f.limit === 1)).toHaveLength(2);
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it.each([
    ["kind=owner_unadmitted", "No private decisions have an owner who lost access."],
    ["kind=owner_inactive", "No open decisions have an owner who left."],
    ["key=decision%3A1", "No decisions match these filters."],
    ["source_uri=zoom%3A%2F%2Fweekly", "No decisions match these filters."],
  ])("keeps an unrelated count warning out of the complete filter %s", async (filter, empty) => {
    window.history.replaceState(null, "", "/admin/review_queue?tab=meetings_chat&" + filter);
    vi.mocked(listReviewQueue)
      .mockResolvedValueOnce({
        ...PAGE,
        degraded: ["decision_trust: review_records_over_cap", "decision_trust: reviewer_count_unread"],
      })
      .mockResolvedValue(PAGE);
    render(<DiscussionReviewTab />);
    await waitFor(() => expect(listReviewQueue).toHaveBeenCalledTimes(2), WAIT);
    expect(sent(0)).toEqual({ limit: 1 });
    expect(screen.queryByText(/too many review records/)).toBeNull();
    expect(screen.queryByRole("button", { name: "Retry checks" })).toBeNull();
    await screen.findByText(empty, {}, WAIT);
    expect(listDecisionEntries).not.toHaveBeenCalled();
  });

  it("drops a private list when the new count refuses access", async () => {
    window.history.replaceState(null, "", "/admin/review_queue?tab=meetings_chat");
    vi.mocked(listDecisionEntries).mockResolvedValue(NO_ENTRIES);
    vi.mocked(listReviewQueue)
      .mockResolvedValueOnce({ ...PAGE, degraded: ["decision_trust: reviewers_unread"] })
      .mockResolvedValueOnce({ ...PAGE, rows: [row()] })
      .mockRejectedValueOnce(new ApiError({ status: 403, code: "AUTH_INSUFFICIENT", message: "refused" }))
      .mockResolvedValue(PAGE);
    render(<DiscussionReviewTab />);
    await screen.findByText(row().outcome, {}, WAIT);
    await userEvent.click(screen.getByRole("button", { name: "Retry checks" }));
    const retry = await screen.findByRole("button", { name: "Retry" }, WAIT);
    expect(screen.queryByText(row().outcome)).toBeNull();
    await userEvent.click(retry);
    await screen.findByText("No decisions wait for review.", {}, WAIT);
  });

  it("keeps the warning when a request to recheck access fails", async () => {
    window.history.replaceState(null, "", "/admin/review_queue?tab=meetings_chat");
    vi.mocked(listDecisionEntries).mockResolvedValue(NO_ENTRIES);
    vi.mocked(listReviewQueue)
      .mockResolvedValueOnce({ ...PAGE, degraded: ["decision_trust: reviewers_unread"] })
      .mockResolvedValueOnce(PAGE)
      .mockRejectedValueOnce(new Error("offline"))
      .mockResolvedValue(PAGE);
    render(<DiscussionReviewTab marked />);
    const retry = await screen.findByRole("button", { name: "Retry checks" }, WAIT);
    await userEvent.click(retry);
    await waitFor(() => expect(listReviewQueue).toHaveBeenCalledTimes(3));
    expect(screen.queryByText("No decisions wait for review.")).toBeNull();
    await userEvent.click(screen.getByRole("button", { name: "Retry checks" }));
    await screen.findByText("No decisions wait for review.", {}, WAIT);
    expect(vi.mocked(listReviewQueue).mock.calls.filter(([, f]) => f.limit !== 1)).toHaveLength(1);
  });

  it.each(["reviewer_count_unread", "roles_unread"])(
    "refreshes just the missing reviewer count after %s without replacing either loaded page",
    async (failure) => {
      window.history.replaceState(null, "", "/admin/review_queue?tab=meetings_chat");
      vi.mocked(listDecisionEntries).mockResolvedValue(NO_ENTRIES);
      const later = row({ memory_id: "m-2", outcome: "Ship on Friday" });
      const note = "decision_trust: reviewer_count_unread (RuntimeError)";
      vi.mocked(listReviewQueue)
        .mockResolvedValueOnce(PAGE)
        .mockResolvedValueOnce({ ...PAGE, rows: [row()], next_cursor: "more", degraded: [note] })
        .mockResolvedValueOnce({ ...PAGE, rows: [later], next_cursor: "last" })
        .mockResolvedValueOnce({ ...PAGE, degraded: [`decision_trust: ${failure} (RuntimeError)`] })
        .mockResolvedValueOnce({ ...PAGE, no_reviewer_count: 3 })
        .mockResolvedValue(PAGE);
      const refresh = vi.fn();
      render(<DiscussionReviewTab onReviewed={refresh} />);
      await userEvent.click(await screen.findByRole("button", { name: "Load more" }, WAIT));
      await screen.findByText(later.outcome, {}, WAIT);
      await userEvent.click(screen.getByRole("button", { name: "Retry checks" }));
      await waitFor(() => expect(listReviewQueue).toHaveBeenCalledTimes(4));
      expect(sent()).toEqual({ limit: 1 });
      expect(screen.queryByText(noReviewerLine(3))).toBeNull();
      await userEvent.click(screen.getByRole("button", { name: "Retry checks" }));
      await screen.findByText(noReviewerLine(3), {}, WAIT);
      expect(refresh).toHaveBeenCalledTimes(2);
      expect(sent()).toEqual({ limit: 1 });
      expect(listReviewQueue).toHaveBeenCalledTimes(5);
      expect(listDecisionEntries).toHaveBeenCalledTimes(1);
      expect(screen.getByText(row().outcome)).toBeInTheDocument();
      expect(screen.getByText(later.outcome)).toBeInTheDocument();
      expect(screen.queryByRole("button", { name: "Retry checks" })).toBeNull();
      await userEvent.click(screen.getByRole("button", { name: "Load more" }));
      expect(sent().cursor).toBe("last");
    },
  );

  it("retries a failed count without rereading healthy pages", async () => {
    window.history.replaceState(null, "", "/admin/review_queue?tab=meetings_chat");
    vi.mocked(listDecisionEntries).mockResolvedValue(NO_ENTRIES);
    const later = row({ memory_id: "m-2", outcome: "Ship on Friday" });
    vi.mocked(listReviewQueue)
      .mockResolvedValueOnce({ ...PAGE, degraded: ["decision_trust: reviewers_unread"] })
      .mockResolvedValueOnce({ ...PAGE, rows: [row()], next_cursor: "more" })
      .mockResolvedValueOnce({ ...PAGE, rows: [later] })
      .mockResolvedValue(PAGE);
    render(<DiscussionReviewTab marked />);
    await userEvent.click(await screen.findByRole("button", { name: "Load more" }, WAIT));
    await screen.findByText(later.outcome, {}, WAIT);
    await userEvent.click(screen.getByRole("button", { name: "Retry checks" }));
    await waitFor(() => expect(screen.queryByRole("button", { name: "Retry checks" })).toBeNull(), WAIT);
    expect(vi.mocked(listReviewQueue).mock.calls.filter(([, f]) => f.limit !== 1)).toHaveLength(2);
    expect(screen.getByText(row().outcome)).toBeInTheDocument();
    expect(screen.getByText(later.outcome)).toBeInTheDocument();
  });

  it("reads the count first and opens on the caller's conversations when any wait", async () => {
    answered({ total: 3, participant_items: 2 });
    render(<DiscussionReviewTab />);
    await waitFor(() => expect(listReviewQueue).toHaveBeenCalledTimes(2), WAIT);
    expect(sent(0)).toEqual({ limit: 1 });
    expect(sent(1)).toMatchObject({ participantMine: true });
  });

  it("says the tab waits for the fleet when a replica runs a build without the op", async () => {
    vi.mocked(listReviewQueue).mockRejectedValueOnce(new ApiError({ status: 503, code: "OVERLOADED", message: "x" }));
    render(<DiscussionReviewTab />);
    await screen.findByText(MEETINGS_UNAVAILABLE, {}, WAIT);
    expect(listReviewQueue).toHaveBeenCalledTimes(1);
  });
});
