import { act, cleanup, render, screen, waitFor, within } from "../../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { DecisionCheckFlag } from "../../api";
import { listReviewQueue, type QueueRow, type ReviewQueuePage } from "../../api/reviewQueue";
import { ApiError } from "../../lib/errors";
import { useStore } from "../../lib/state";
import { COPY_LINK, REOPEN } from "../../components/DecisionReviewActions";
import { ACTIONS_UNREAD, DiscussionReviewPanel, MARKED_CAPTION } from "./DiscussionReview";

// The Meetings and chat tab's list. These fail when a filter is applied here instead of
// sent (the server's page, count and cursor would disagree with what shows), when a link's
// meeting or decision is read inside the window, when an empty state names the wrong
// conversations, when a row's quote loses its check-flag marks, its dimmed turns or its
// recording file, when refusals render as one disabled button each, or when a failed read
// shows as an empty queue.

vi.mock("../../api/reviewQueue", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api/reviewQueue")>()),
  listReviewQueue: vi.fn(),
}));

const WAIT = { timeout: 5000 };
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

function row(over: Partial<QueueRow> = {}): QueueRow {
  return {
    memory_id: "m-1",
    namespace: "ns-a",
    memory_key: "decision:1",
    content_sha256: "a".repeat(64),
    version: 3,
    outcome: "Roll out payments in Rusk at 18%",
    category: "release",
    scenario: "payments",
    origin: "meeting",
    confirmation: {
      state: "unconfirmed",
      by: [],
      process_checked: false,
      stale_review: false,
      needs_evidence: false,
      marked_wrong: null,
    },
    check_flags: [],
    item: {
      title: "Weekly planning",
      topic: "",
      item_time: "2026-11-03T14:00:00Z",
      source_uri: "zoom://weekly",
      source_name: "zoom",
      link: "https://zoom.us/rec/share/x",
    },
    quote: {
      text: "Ben: we roll out in Russia at 18% next week",
      turn_id: 2,
      speaker: "Ben",
      offset_start_ms: 5000,
      offset_end_ms: 9000,
      said_at: "2026-11-03T14:20:00Z",
      permalink: "",
      recording_file: 2,
      recording_files: 2,
      offset_text: "0:05 into recording 2 of 2",
      link: "https://zoom.us/rec/share/x",
      link_kind: "recording",
      time_precision: "turn",
      section_window: "",
      check_spans: [],
      low_confidence_spans: [],
      turn_before: "Ana Ruiz: Where do we start?",
      turn_after: "Cy: Agreed.",
    },
    more_quotes_count: 0,
    more_quotes: [],
    review_actions: ["confirm"],
    review_refusals: {},
    review_refusal_text: {},
    caller_participant: true,
    caller_review: "",
    ...over,
  };
}

const answered = (page: Partial<ReviewQueuePage>) => vi.mocked(listReviewQueue).mockResolvedValue({ ...PAGE, ...page });
const sent = (n = -1) => {
  const calls = vi.mocked(listReviewQueue).mock.calls;
  return calls[n < 0 ? calls.length + n : n][1];
};

function show(probe = { total: 0, participant_items: 0 }) {
  render(<DiscussionReviewPanel probe={probe} />);
}

describe("DiscussionReviewPanel", () => {
  beforeEach(() => {
    vi.mocked(listReviewQueue).mockReset();
    answered({});
    act(() => {
      useStore.setState({ identity: { org: "acme", namespace: "ns-a", agent: "loom-ui" } });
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
    await screen.findByText("No meeting or Slack decisions wait for review.", {}, WAIT);
    expect(sent().origin).toBeUndefined();
    await userEvent.click(screen.getByRole("button", { name: "Slack" }));
    await screen.findByText("No Slack decisions wait for review.", {}, WAIT);
    expect(sent().origin).toBe("chat");
    await userEvent.click(screen.getByRole("button", { name: "Meetings" }));
    await screen.findByText("No meeting decisions wait for review.", {}, WAIT);
    expect(sent().origin).toBe("meeting");
    expect(sent().windowDays).toBeUndefined();
    await userEvent.click(screen.getByRole("button", { name: "Include older than 30 days" }));
    await waitFor(() => expect(sent().windowDays).toBe(0), WAIT);
  });

  it.each([
    ["All", "Nothing from conversations you were in. 12 others wait."],
    ["Meetings", "Nothing from meetings you attended. 12 others wait."],
    ["Slack", "Nothing from Slack conversations you were in. 12 others wait."],
  ])("with the participant filter on and nothing of theirs, %s says so and counts the others", async (origin, line) => {
    show({ total: 14, participant_items: 2 });
    await screen.findByText("Nothing from conversations you were in. 12 others wait.", {}, WAIT);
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
            flag(),
            flag({ category: "name", text: "Russia", char_start: 20, char_end: 26, suggestion: "Rusk" }),
            flag({ field: "outcome", char_start: 0, char_end: 4 }),
          ],
        }),
      ],
    });
    show();
    const item = await screen.findByRole("listitem", {}, WAIT);
    expect(within(item).getByText("From a meeting transcript")).toBeInTheDocument();
    expect(within(item).getByText("Weekly planning")).toBeInTheDocument();
    expect(item.querySelector("#flag-m-1-0")?.textContent).toBe("Russia (check flag: name, may be Rusk)");
    expect(item.querySelector("#flag-m-1-1")?.textContent).toBe("18 (check flag: number)");
    expect(item.querySelector("#flag-m-1-2")).toBeNull();
    const before = within(item).getByText("Ana Ruiz: Where do we start?");
    expect(before.className).toContain("text-text-muted");
    expect(before.className).not.toContain("opacity");
    expect(within(item).getByText(/0:05 into recording 2 of 2/)).toBeInTheDocument();
    expect(within(item).getByRole("button", { name: "Open recording" })).toBeInTheDocument();
    expect(within(item).getByText("(Nov 3, 2026, 14:00 UTC)", { exact: false })).toHaveClass("sr-only");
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
    await screen.findByText("No meeting or Slack decisions wait for review.", {}, WAIT);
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

  it("says when the actions went unread", async () => {
    answered({ rows: [row({ review_actions: [] })], degraded: ["decision_trust: roles_unread"] });
    show();
    expect(await screen.findByText(ACTIONS_UNREAD, {}, WAIT)).toBeInTheDocument();
  });

  it("a failed read is an error with Retry, never an empty queue", async () => {
    vi.mocked(listReviewQueue).mockRejectedValueOnce(new ApiError({ status: 503, code: "UNAVAILABLE", message: "x" }));
    show();
    expect(await screen.findByText("Couldn't load the decisions that wait for review", {}, WAIT)).toBeInTheDocument();
    expect(screen.queryByText("No meeting or Slack decisions wait for review.")).toBeNull();
    await userEvent.click(screen.getByRole("button", { name: "Retry" }));
    await screen.findByText("No meeting or Slack decisions wait for review.", {}, WAIT);
  });
});
