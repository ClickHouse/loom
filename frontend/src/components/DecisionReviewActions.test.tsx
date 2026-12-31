import { act, cleanup, render, screen, waitFor, within } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import type { ComponentProps } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { DecisionCheckFlag, DecisionConfirmation, DecisionOrigin, DecisionProposedRevision } from "../api";
import type { ReviewResult } from "../api/decisionReview";
import { ApiError } from "../lib/errors";
import { axeViolations } from "../test/axe";
import {
  ACCEPTED,
  ACCEPT_LINE,
  CHANGED_LINE,
  CONFIRMS_LINE,
  COPY_LINK,
  DECLINED,
  DECLINE_QUESTION,
  DRAWN_FROM_ITEMS_LINE,
  DecisionReviewActions,
  EDIT_DRAWN_FROM_ITEMS_NOTICE,
  LINKED,
  MARKED_WRONG,
  MARK_WITHDRAWN,
  NOT_LINKED,
  PERSON_HELP,
  REASON_DRAWN_FROM_ITEMS_LINE,
  REOPENED,
  REOPENED_AS_ADMIN,
  RECORD_UNREAD,
  WITHDRAWN_EDIT_STAYS,
  WITHDRAW_EDIT_STAYS,
  WITHDRAW_MARK,
  changedFields,
  confirmFlagsLine,
  decisionLink,
  linkedWords,
  type ReviewFields,
} from "./DecisionReviewActions";
import { STALE_REVISION_LINE } from "./ProposedRevision";
import { ACTIONS_UNREAD_LINE, BEING_UPDATED, REVIEWS_OVER_CAP_LINE, REVIEWS_UNREAD_LINE } from "./DecisionTrust";

// A decision's review actions come from the read: Confirm, Edit and confirm…, Mark as
// wrong… and Withdraw my confirmation (Reopen on a decision marked wrong) when offered, and
// a refused action shown closed with the server's own sentence.

vi.mock("./Toast", () => ({ toast: vi.fn(), toastError: vi.fn(), toastErrorLine: vi.fn() }));
vi.mock("../api/decisionReview", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api/decisionReview")>()),
  reviewDecision: vi.fn(),
  previewCorrection: vi.fn(),
}));
vi.mock("../api/decisions", () => ({ readDecisionForReview: vi.fn() }));
import { readDecisionForReview } from "../api/decisions";
import { previewCorrection, reviewDecision } from "../api/decisionReview";
import { toast, toastErrorLine } from "./Toast";

const SHA = "c".repeat(64);
const NOT_ON_LIST =
  "You aren't on this meeting's attendee list as ana@acme.com. Ask someone with write access to this namespace to confirm it.";
const WRITER = "Confirming needs write access to this namespace.";
const UNCONFIRMED: DecisionConfirmation = {
  state: "unconfirmed",
  by: [],
  process_checked: false,
  stale_review: false,
  needs_evidence: false,
  marked_wrong: null,
};

const result = (participant: boolean, actor = "human:ana@acme.com"): ReviewResult => ({
  changed: true,
  memory_id: "m1",
  namespace: "team",
  version: 4,
  content_sha256: SHA,
  status: "active",
  confirmation: {
    state: "confirmed",
    by: [{ actor, at: "2026-11-03T14:12:00Z", participant }],
    process_checked: false,
    stale_review: false,
    needs_evidence: false,
    marked_wrong: null,
  },
  review_id: "r1",
  actor,
  check_flags_reviewed: 0,
  sha256_before: SHA,
  participant,
});

function show(
  fields: ReviewFields,
  origin: DecisionOrigin = "meeting",
  onReviewed = () => {},
  status = "active",
  more: Partial<ComponentProps<typeof DecisionReviewActions>> = {},
) {
  return render(
    <DecisionReviewActions
      org="dev"
      namespace="team"
      memoryId="m1"
      memoryKey="decision:redis"
      origin={origin}
      status={status}
      contentSha256={SHA}
      fields={fields}
      onReviewed={onReviewed}
      {...more}
    />,
  );
}

const REVISION: DecisionProposedRevision = {
  proposed_revision_id: "pr1",
  base_record_id: "rec1",
  said_at: "2026-11-05T10:00:00Z",
  source: { title: "Cache review", origin: "meeting", link: "" },
  quotes: [],
  changes: [{ field: "outcome", current: "Drop the session cache", proposed: "Keep the session cache at 80 MB" }],
};

const VERSION = "1152921504606846977";
const RECORD_VERSION = "a".repeat(64);
const RECORD = {
  version_text: VERSION,
  review_record_version: RECORD_VERSION,
  memory_key: "decision:redis",
  scenario: "Session cache",
  outcome: "Drop the session cache",
  reasoning: "One cache is enough",
  alternatives: ["Keep both"],
  decision_maker: "Ana",
  owner: "Ben",
  due: "2026-12-01",
  made_at: "2026-11-03T14:12:00Z",
};

// A document a refusal of review text drawn from restricted documents names.
const PLAN = "knowledge:acl-0123456789abcdef01234567/https://docs.example.com/plan";
// That refusal, naming `items` when given; the server names at most `write_label_max_items`
// documents and counts them all.
const drawn = (items?: string[]) =>
  new ApiError({
    status: 422,
    code: "VALIDATION_FAILED",
    message: "Save it with memory.set.",
    detail: { reason: "derived_from_mirror", namespaces: [], ...(items ? { items, items_total: 3 } : {}) },
  });

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe("DecisionReviewActions", () => {
  it("offers a writer or a participant Confirm, and Withdraw my confirmation once confirmed", async () => {
    show({ review_actions: ["confirm"], review_refusals: {}, review_refusal_text: {} });
    const confirm = screen.getByRole("button", { name: "Confirm" });
    expect(confirm).not.toHaveAttribute("aria-disabled");
    expect(screen.queryByRole("button", { name: "Withdraw my confirmation" })).toBeNull();
    expect(await axeViolations(document.body)).toEqual([]);
    cleanup();
    show({ review_actions: ["withdraw"], review_refusals: {}, review_refusal_text: {} });
    expect(screen.queryByRole("button", { name: "Confirm" })).toBeNull();
    expect(screen.getByRole("button", { name: "Withdraw my confirmation" })).not.toHaveAttribute("aria-disabled");
  });

  it.each([
    ["a reader who took no part", "meeting", NOT_ON_LIST],
    ["a reader of a recorded decision", "recorded", WRITER],
  ] as const)("shows %s Confirm closed, with exactly the server's sentence", async (_who, origin, text) => {
    show(
      {
        review_actions: [],
        review_refusals: { confirm: "x" },
        review_refusal_text: { confirm: text },
      },
      origin,
    );
    const confirm = screen.getByRole("button", { name: "Confirm" });
    expect(confirm).toHaveAttribute("aria-disabled", "true");
    expect(confirm).toHaveAccessibleDescription(text);
    expect(text.includes("service account")).toBe(false);
    await userEvent.hover(confirm);
    expect((await screen.findByRole("tooltip")).textContent).toBe(text);
  });

  it("shows no action whose refusal has no sentence, and nothing for a server a release behind", () => {
    const { container } = show({
      review_actions: [],
      review_refusals: { withdraw: "person_required" },
    });
    expect(container).toBeEmptyDOMElement();
    cleanup();
    expect(show({}).container).toBeEmptyDOMElement();
  });

  it.each([
    ["meeting", "Confirm the meeting decided this, as written. It doesn't mean you agree."],
    ["chat", "Confirm the conversation decided this, as written. It doesn't mean you agree."],
    ["email", "Confirm the email thread decided this, as written. It doesn't mean you agree."],
    ["issue", "Confirm the issue thread decided this, as written. It doesn't mean you agree."],
    ["document", "Confirm this decision is right, as written."],
    ["recorded", "Confirm this decision is right, as written."],
  ] as const)("says what a confirm of a %s decision means", async (origin, tip) => {
    show({ review_actions: ["confirm"] }, origin);
    await userEvent.hover(screen.getByRole("button", { name: "Confirm" }));
    expect(await screen.findByRole("tooltip")).toHaveTextContent(tip);
  });

  it("confirms the text it shows and undoes it with a withdraw", async () => {
    const reviewed = vi.fn();
    vi.mocked(reviewDecision).mockResolvedValue(result(true));
    show({ review_actions: ["confirm"] }, "meeting", reviewed);
    await userEvent.click(screen.getByRole("button", { name: "Confirm" }));
    await waitFor(() =>
      expect(reviewDecision).toHaveBeenCalledWith({ org: "dev", namespace: "team" }, "m1", "confirm", {
        ifMatch: SHA,
      }),
    );
    expect(toast).toHaveBeenCalledWith("Confirmed. Shown as confirmed by you (participant).", "ok", {
      action: expect.objectContaining({ label: "Undo" }),
    });
    expect(reviewed).toHaveBeenCalled();
    const undo = vi.mocked(toast).mock.calls[0]?.[2]?.action;
    vi.mocked(reviewDecision).mockResolvedValue(result(false));
    undo?.run();
    await waitFor(() =>
      expect(reviewDecision).toHaveBeenLastCalledWith({ org: "dev", namespace: "team" }, "m1", "withdraw", {
        ifMatch: undefined,
      }),
    );
    await waitFor(() => expect(toast).toHaveBeenLastCalledWith("Confirmation withdrawn.", "ok"));
  });

  // The caller's own record decides "(participant)": the newest confirmation may be another
  // person's, as after a repeat confirm by Ana once Ben, who attended, confirmed.
  it("names no participation the caller's own record lacks", async () => {
    const ben = { actor: "human:ben@acme.com", at: "2026-11-03T15:00:00Z", participant: true };
    const mine = result(false);
    vi.mocked(reviewDecision).mockResolvedValue({
      ...mine,
      changed: false,
      confirmation: { ...mine.confirmation, by: [ben, ...mine.confirmation.by] },
    });
    show({ review_actions: ["confirm"] }, "document");
    await userEvent.click(screen.getByRole("button", { name: "Confirm" }));
    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith("Confirmed. Shown as confirmed by you.", "ok", expect.anything()),
    );
  });

  it("says the decision changed when the confirm is refused for another text", async () => {
    const reviewed = vi.fn();
    vi.mocked(reviewDecision).mockRejectedValue(
      new ApiError({ status: 409, code: "PRECONDITION_FAILED", message: "changed" }),
    );
    show({ review_actions: ["confirm"] }, "meeting", reviewed);
    await userEvent.click(screen.getByRole("button", { name: "Confirm" }));
    await waitFor(() => expect(toast).toHaveBeenCalledWith(CHANGED_LINE, "info"));
    expect(reviewed).toHaveBeenCalled();
  });

  // Fails when a decision its remaining sources are stating again offers an action, or
  // when the server's refusal of one reads as a change of its text.
  it("closes every action while the decision is being updated from its remaining sources", async () => {
    const actions = ["confirm", "correct", "reject"] as const;
    show({
      review_actions: [],
      review_refusals: Object.fromEntries(actions.map((a) => [a, "rederiving"])),
      review_refusal_text: Object.fromEntries(actions.map((a) => [a, BEING_UPDATED])),
    });
    for (const name of ["Confirm", "Edit and confirm…", "Mark as wrong…"]) {
      const button = screen.getByRole("button", { name });
      expect(button).toHaveAttribute("aria-disabled", "true");
      expect(button).toHaveAccessibleDescription(BEING_UPDATED);
    }
    cleanup();
    vi.mocked(reviewDecision).mockRejectedValue(
      new ApiError({ status: 409, code: "PRECONDITION_FAILED", detail: { reason: "rederiving" } }),
    );
    show({ review_actions: ["confirm"] });
    await userEvent.click(screen.getByRole("button", { name: "Confirm" }));
    await waitFor(() => expect(toast).toHaveBeenCalledWith(BEING_UPDATED, "info"));
  });

  // Confirm marks every open check flag as checked, so it names them first; with none open
  // it sends at once.
  it("asks before a confirm marks open check flags as checked", async () => {
    const flag = (category: DecisionCheckFlag["category"], text: string, more: Partial<DecisionCheckFlag> = {}) => ({
      category,
      text,
      field: "outcome" as const,
      quote_index: null,
      char_start: 0,
      char_end: text.length,
      offset_ms: null,
      said_at: null,
      suggestion: "",
      reviewed: false,
      ...more,
    });
    const flags = [flag("number", "18"), flag("name", "Russia"), flag("term_near", "Russia", { suggestion: "Rusk" })];
    const line =
      "Confirming marks 2 check flags as checked: 18 · number, Russia · name · may be 'Rusk'. Check them against the quote and the recording first.";
    expect(confirmFlagsLine(flags)).toBe(line);
    expect(confirmFlagsLine(flags.map((f) => ({ ...f, reviewed: true })))).toBe("");
    expect(confirmFlagsLine(undefined)).toBe("");
    const reviewed = vi.fn();
    vi.mocked(reviewDecision).mockResolvedValue(result(true));
    show({ review_actions: ["confirm"], check_flags: flags }, "meeting", reviewed);
    await userEvent.click(screen.getByRole("button", { name: "Confirm" }));
    const dialog = await screen.findByRole("dialog");
    expect(dialog).toHaveTextContent(line);
    expect(reviewDecision).not.toHaveBeenCalled();
    expect(await axeViolations(document.body)).toEqual([]);
    await userEvent.click(screen.getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(reviewDecision).not.toHaveBeenCalled();
    await userEvent.click(screen.getByRole("button", { name: "Confirm" }));
    const again = await screen.findByRole("dialog");
    await userEvent.click(within(again).getByRole("button", { name: "Confirm" }));
    await waitFor(() =>
      expect(reviewDecision).toHaveBeenCalledWith({ org: "dev", namespace: "team" }, "m1", "confirm", {
        ifMatch: SHA,
      }),
    );
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(reviewed).toHaveBeenCalled();
    cleanup();
    vi.mocked(reviewDecision).mockClear();
    show({ review_actions: ["confirm"], check_flags: flags.map((f) => ({ ...f, reviewed: true })) });
    await userEvent.click(screen.getByRole("button", { name: "Confirm" }));
    await waitFor(() => expect(reviewDecision).toHaveBeenCalledTimes(1));
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it("offers Edit and confirm… wherever the read offers it, every origin and recorded included", () => {
    for (const origin of ["meeting", "chat", "email", "issue", "document", "recorded"] as const) {
      show({ review_actions: ["confirm", "correct", "reject"] }, origin);
      expect(screen.getByRole("button", { name: "Edit and confirm…" })).toBeInTheDocument();
      expect(screen.getByRole("button", { name: "Mark as wrong…" })).toBeInTheDocument();
      cleanup();
    }
  });

  // The server's sentence names API calls a person in the dashboard cannot send.
  it("says in its own words that an edit or a mark drawn from restricted documents was not saved", async () => {
    const drawn = new ApiError({
      status: 422,
      code: "VALIDATION_FAILED",
      message: "Save it with memory.set.",
      detail: { reason: "derived_from_mirror" },
    });
    vi.mocked(readDecisionForReview).mockResolvedValue(RECORD);
    vi.mocked(reviewDecision).mockRejectedValue(drawn);
    show({ review_actions: ["confirm", "correct", "reject"] });
    await userEvent.click(screen.getByRole("button", { name: "Edit and confirm…" }));
    const outcome = await screen.findByLabelText("Outcome");
    await userEvent.type(outcome, " at 80 MB");
    await userEvent.click(screen.getByRole("button", { name: "Save and confirm" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(DRAWN_FROM_ITEMS_LINE);
    cleanup();
    show({ review_actions: ["confirm", "reject"] });
    await userEvent.click(screen.getByRole("button", { name: "Mark as wrong…" }));
    await userEvent.type(await screen.findByLabelText(/Reason/), "Not decided here");
    await userEvent.click(screen.getByRole("button", { name: "Mark as wrong" }));
    await waitFor(() => expect(toastErrorLine).toHaveBeenCalledWith(REASON_DRAWN_FROM_ITEMS_LINE, drawn));
  });

  it("clears a late preview warning when the save checked the version and linked the owner", async () => {
    let answerPreview!: (answer: ReviewResult) => void;
    let answerSave!: (answer: ReviewResult) => void;
    vi.mocked(readDecisionForReview).mockResolvedValue(RECORD);
    vi.mocked(previewCorrection).mockReturnValueOnce(
      new Promise<ReviewResult>((resolve) => {
        answerPreview = resolve;
      }),
    );
    vi.mocked(reviewDecision).mockReturnValueOnce(
      new Promise<ReviewResult>((resolve) => {
        answerSave = resolve;
      }),
    );
    show({ review_actions: ["confirm", "correct"] });
    await userEvent.click(screen.getByRole("button", { name: "Edit and confirm…" }));
    await userEvent.type(await screen.findByLabelText("Owner"), "a");
    await userEvent.click(screen.getByRole("button", { name: "Save and confirm" }));
    expect(reviewDecision).toHaveBeenCalledTimes(1);
    await act(async () =>
      answerPreview({ ...result(false), dry_run: true, changed: false, ignored_args: ["if_version"] }),
    );
    await act(async () =>
      answerSave({
        ...result(false),
        stored_people: { owner: "carl@acme.com", owner_basis: "reviewed", unlinked: [] },
      }),
    );
    expect(await screen.findByRole("button", { name: "Done" })).toBeInTheDocument();
    expect(screen.getByRole("status")).toHaveTextContent(LINKED);
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it.each(["if_version", "if_record_version"])("stops before saving if the preview ignored %s", async (field) => {
    vi.mocked(readDecisionForReview).mockResolvedValue(RECORD);
    vi.mocked(previewCorrection).mockResolvedValue({
      ...result(false),
      dry_run: true,
      changed: false,
      ignored_args: [field],
    });
    show({ review_actions: ["confirm", "correct"] });
    await userEvent.click(screen.getByRole("button", { name: "Edit and confirm…" }));
    await userEvent.type(await screen.findByLabelText("Owner"), "a");
    expect(await screen.findByRole("alert")).toHaveTextContent("This server cannot check for newer edits.");
    expect(screen.getByRole("button", { name: "Save and confirm" })).toBeDisabled();
    expect(reviewDecision).not.toHaveBeenCalled();
  });

  it.each([
    {
      status: 422,
      code: "UNKNOWN_ARGUMENT",
      ignored_args: ["dry_run", "if_version"],
      message: "This server cannot check for newer edits.",
    },
    {
      status: 422,
      code: "VALIDATION_FAILED",
      ignored_args: ["if_record_version"],
      message: "This server cannot check for newer edits.",
    },
    { status: 409, code: "PRECONDITION_FAILED", ignored_args: [], message: CHANGED_LINE },
  ])(
    "blocks a save after a $code preview that could not verify the version",
    async ({ status, code, ignored_args, message }) => {
      vi.mocked(readDecisionForReview).mockResolvedValue(RECORD);
      vi.mocked(previewCorrection).mockRejectedValue(new ApiError({ status, code, detail: { ignored_args } }));
      show({ review_actions: ["confirm", "correct"] });
      await userEvent.click(screen.getByRole("button", { name: "Edit and confirm…" }));
      await userEvent.type(await screen.findByLabelText("Owner"), "a");
      expect(await screen.findByRole("alert")).toHaveTextContent(message);
      const save = screen.getByRole("button", { name: "Save and confirm" });
      expect(save).toBeDisabled();
      await userEvent.click(save);
      expect(reviewDecision).not.toHaveBeenCalled();
    },
  );

  it("warns when a different server saved the correction without checking the version", async () => {
    vi.mocked(readDecisionForReview).mockResolvedValue(RECORD);
    vi.mocked(previewCorrection).mockResolvedValue({ ...result(false), dry_run: true, changed: false });
    vi.mocked(reviewDecision).mockResolvedValue({ ...result(false), ignored_args: ["if_version"] });
    show({ review_actions: ["confirm", "correct"] });
    await userEvent.click(screen.getByRole("button", { name: "Edit and confirm…" }));
    await userEvent.type(await screen.findByLabelText("Outcome"), "!");
    await userEvent.click(screen.getByRole("button", { name: "Save and confirm" }));
    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith(
        "The server skipped the version check. Reload the decision and verify the result before trying again.",
        "info",
      ),
    );
    expect(toast).toHaveBeenCalledTimes(1);
  });

  it("sends the correction's dry run once, on the first change, and says nothing when it passes", async () => {
    vi.mocked(readDecisionForReview).mockResolvedValue(RECORD);
    vi.mocked(previewCorrection).mockResolvedValue({ ...result(false), changed: false, dry_run: true });
    vi.mocked(reviewDecision).mockResolvedValue(result(false));
    show({ review_actions: ["confirm", "correct"] });
    await userEvent.click(screen.getByRole("button", { name: "Edit and confirm…" }));
    const outcome = await screen.findByLabelText("Outcome");
    expect(previewCorrection).not.toHaveBeenCalled();
    // A trailing space is no change; the first letter after it is.
    await userEvent.type(outcome, " at 80 MB");
    await userEvent.type(screen.getByLabelText("Owner"), "a");
    expect(previewCorrection).toHaveBeenCalledTimes(1);
    expect(previewCorrection).toHaveBeenCalledWith(
      { org: "dev", namespace: "team" },
      "m1",
      SHA,
      { ifVersion: VERSION, ifRecordVersion: RECORD_VERSION },
      { outcome: "Drop the session cache a" },
      expect.any(AbortSignal),
    );
    await userEvent.click(screen.getByRole("button", { name: "Save and confirm" }));
    await waitFor(() => expect(reviewDecision).toHaveBeenCalledTimes(1));
    expect(previewCorrection).toHaveBeenCalledTimes(1);
    expect(screen.queryByText(EDIT_DRAWN_FROM_ITEMS_NOTICE)).toBeNull();
  });

  it("says before the save that the text may draw on restricted documents, naming them only when served", async () => {
    vi.mocked(readDecisionForReview).mockResolvedValue(RECORD);
    vi.mocked(previewCorrection).mockRejectedValue(drawn([PLAN]));
    vi.mocked(reviewDecision).mockRejectedValue(drawn([PLAN]));
    show({ review_actions: ["confirm", "correct"] });
    await userEvent.click(screen.getByRole("button", { name: "Edit and confirm…" }));
    await userEvent.type(await screen.findByLabelText("Outcome"), "!");
    expect(await screen.findByRole("status")).toHaveTextContent(EDIT_DRAWN_FROM_ITEMS_NOTICE);
    expect(screen.getByText(`Drawn from: ${PLAN} and 2 more`)).toBeInTheDocument();
    expect(await axeViolations(document.body)).toEqual([]);
    // The save is still offered: the reads may leave the window first.
    await userEvent.click(screen.getByRole("button", { name: "Save and confirm" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(DRAWN_FROM_ITEMS_LINE);
    expect(screen.queryByText(EDIT_DRAWN_FROM_ITEMS_NOTICE)).toBeNull();
    expect(screen.getByText(`Drawn from: ${PLAN} and 2 more`)).toBeInTheDocument();
    cleanup();
    vi.mocked(previewCorrection).mockRejectedValue(drawn());
    show({ review_actions: ["confirm", "correct"] });
    await userEvent.click(screen.getByRole("button", { name: "Edit and confirm…" }));
    await userEvent.type(await screen.findByLabelText("Outcome"), "!");
    expect(await screen.findByRole("status")).toHaveTextContent(EDIT_DRAWN_FROM_ITEMS_NOTICE);
    expect(screen.queryByText(/^Drawn from:/)).toBeNull();
  });

  it("aborts the dry run when the editor closes", async () => {
    vi.mocked(readDecisionForReview).mockResolvedValue(RECORD);
    vi.mocked(previewCorrection).mockReturnValueOnce(new Promise<ReviewResult>(() => {}));
    show({ review_actions: ["confirm", "correct"] });
    await userEvent.click(screen.getByRole("button", { name: "Edit and confirm…" }));
    await userEvent.type(await screen.findByLabelText("Outcome"), "!");
    expect(previewCorrection).toHaveBeenCalledTimes(1);
    const signal = vi.mocked(previewCorrection).mock.calls[0][5] as AbortSignal;
    expect(signal.aborted).toBe(false);
    await userEvent.click(screen.getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(signal.aborted).toBe(true);
  });

  it("says nothing of a refused dry run once a save that sent a person succeeds, nor of one answered after it", async () => {
    vi.mocked(readDecisionForReview).mockResolvedValue(RECORD);
    vi.mocked(previewCorrection).mockRejectedValue(drawn([PLAN]));
    vi.mocked(reviewDecision).mockResolvedValue({
      ...result(false),
      stored_people: { owner: "carl@acme.com", owner_basis: "reviewed", unlinked: [] },
    });
    // The Done view stays open on what the save linked, with no word of the refusal.
    const savedOwner = async () => {
      await userEvent.click(screen.getByRole("button", { name: "Save and confirm" }));
      await screen.findByRole("button", { name: "Done" });
      expect(screen.getByRole("status")).toHaveTextContent(LINKED);
      expect(screen.queryByText(EDIT_DRAWN_FROM_ITEMS_NOTICE)).toBeNull();
      expect(screen.queryByText(/^Drawn from:/)).toBeNull();
    };
    show({ review_actions: ["confirm", "correct"] });
    await userEvent.click(screen.getByRole("button", { name: "Edit and confirm…" }));
    await userEvent.type(await screen.findByLabelText("Owner"), "a");
    expect(await screen.findByRole("status")).toHaveTextContent(EDIT_DRAWN_FROM_ITEMS_NOTICE);
    await savedOwner();
    cleanup();
    // A dry run still unanswered when the save succeeds is aborted, and its late refusal,
    // one the abort did not stop in time, says nothing.
    let refuse: (e: unknown) => void = () => {};
    vi.mocked(previewCorrection).mockImplementationOnce(
      () =>
        new Promise<ReviewResult>((_, reject) => {
          refuse = reject;
        }),
    );
    show({ review_actions: ["confirm", "correct"] });
    await userEvent.click(screen.getByRole("button", { name: "Edit and confirm…" }));
    await userEvent.type(await screen.findByLabelText("Owner"), "a");
    const signal = vi.mocked(previewCorrection).mock.lastCall?.[5] as AbortSignal;
    await savedOwner();
    expect(signal.aborted).toBe(true);
    await act(async () => refuse(drawn([PLAN])));
    expect(screen.getByRole("button", { name: "Done" })).toBeInTheDocument();
    expect(screen.queryByText(EDIT_DRAWN_FROM_ITEMS_NOTICE)).toBeNull();
  });

  it("says nothing before the save for a dry run refused otherwise, as by a server a release behind", async () => {
    vi.mocked(readDecisionForReview).mockResolvedValue(RECORD);
    vi.mocked(previewCorrection).mockRejectedValue(
      new ApiError({
        status: 422,
        code: "UNKNOWN_ARGUMENT",
        message: "decision.review does not take 'dry_run' on this server; nothing was changed.",
        detail: { ignored_args: ["dry_run"] },
      }),
    );
    vi.mocked(reviewDecision).mockResolvedValue(result(false));
    show({ review_actions: ["confirm", "correct"] });
    await userEvent.click(screen.getByRole("button", { name: "Edit and confirm…" }));
    await userEvent.type(await screen.findByLabelText("Outcome"), "!");
    await waitFor(() => expect(previewCorrection).toHaveBeenCalledTimes(1));
    expect(screen.queryByRole("status")).toBeNull();
    expect(screen.queryByRole("alert")).toBeNull();
    await userEvent.click(screen.getByRole("button", { name: "Save and confirm" }));
    await waitFor(() => expect(reviewDecision).toHaveBeenCalledTimes(1));
  });

  it("sends only the fields the editor changed, at the text it shows", async () => {
    vi.mocked(readDecisionForReview).mockResolvedValue({
      version_text: VERSION,
      review_record_version: RECORD_VERSION,
      outcome: "Drop the Redis session cache",
      reasoning: "One cache is enough",
      alternatives: ["Keep both"],
      decision_maker: "",
    });
    vi.mocked(reviewDecision).mockResolvedValue(result(false));
    show({ review_actions: ["confirm", "correct", "reject"] });
    await userEvent.click(screen.getByRole("button", { name: "Edit and confirm…" }));
    const outcome = await screen.findByLabelText("Outcome");
    expect(screen.getByRole("button", { name: "Save and confirm" })).toBeDisabled();
    await userEvent.clear(outcome);
    await userEvent.type(outcome, "Keep the in-process cache at 80 MB");
    await userEvent.click(screen.getByRole("button", { name: "Save and confirm" }));
    await waitFor(() =>
      expect(reviewDecision).toHaveBeenCalledWith({ org: "dev", namespace: "team" }, "m1", "correct", {
        ifMatch: SHA,
        ifVersion: VERSION,
        ifRecordVersion: RECORD_VERSION,
        fields: { outcome: "Keep the in-process cache at 80 MB" },
      }),
    );
    // No Undo: a withdraw would take back the confirmation and leave the edit.
    expect(toast).toHaveBeenCalledWith("Edited and confirmed. Shown as confirmed by you.", "ok");
  });

  it("counts a blank, an unchanged or a reordered-whitespace field as no change", () => {
    const was = { outcome: "A", reasoning: "B", alternatives: "x\ny", owner: "Ben", due: "", decision_maker: "" };
    expect(
      changedFields(was, { ...was, outcome: " A ", reasoning: "", alternatives: "x\n\n y ", owner: " Ben " }),
    ).toEqual({});
    expect(changedFields(was, { ...was, alternatives: "x" })).toEqual({ alternatives: ["x"] });
  });

  it("sends a people field emptied as '', which clears it", () => {
    const was = { outcome: "A", reasoning: "B", alternatives: "", owner: "Ben", due: "2026-12-01", decision_maker: "" };
    expect(changedFields(was, { ...was, owner: "", due: "", decision_maker: "ana@acme.com" })).toEqual({
      owner: "",
      due: "",
      decision_maker: "ana@acme.com",
    });
  });

  it("edits the people fields with a Clear control each, the helper text and what saving does", async () => {
    vi.mocked(readDecisionForReview).mockResolvedValue(RECORD);
    vi.mocked(reviewDecision).mockResolvedValue({
      ...result(false),
      stored_people: { owner: "carl@acme.com", owner_basis: "reviewed", decision_maker: "Ana", unlinked: [] },
    });
    show({ review_actions: ["confirm", "correct"] }, "recorded");
    await userEvent.click(screen.getByRole("button", { name: "Edit and confirm…" }));
    const owner = await screen.findByLabelText("Owner");
    expect(owner).toHaveValue("Ben");
    expect(screen.getByLabelText("Decision maker")).toHaveValue("Ana");
    expect(screen.getByLabelText("Due")).toHaveValue("2026-12-01");
    // The helper text describes each person field.
    expect(screen.getAllByText(PERSON_HELP)).toHaveLength(1);
    expect(owner).toHaveAccessibleDescription(PERSON_HELP);
    expect(screen.getByLabelText("Decision maker")).toHaveAccessibleDescription(PERSON_HELP);
    expect(screen.getByRole("dialog")).toHaveTextContent(CONFIRMS_LINE);
    await userEvent.click(screen.getByRole("button", { name: "Clear Due" }));
    await userEvent.clear(owner);
    await userEvent.type(owner, "carl@acme.com");
    await userEvent.click(screen.getByRole("button", { name: "Save and confirm" }));
    await waitFor(() =>
      expect(reviewDecision).toHaveBeenCalledWith({ org: "dev", namespace: "team" }, "m1", "correct", {
        ifMatch: SHA,
        ifVersion: VERSION,
        ifRecordVersion: RECORD_VERSION,
        fields: { owner: "carl@acme.com", due: "" },
      }),
    );
    // Beside the person field sent, what the answer says of its link; then Done closes.
    expect(await screen.findByRole("status")).toHaveTextContent(LINKED);
    await userEvent.click(screen.getByRole("button", { name: "Done" }));
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it("says a saved person field the answer names in `unlinked` is not linked", () => {
    expect(linkedWords({ owner: "Carl", unlinked: ["owner"] }, "owner")).toBe(NOT_LINKED);
    expect(linkedWords({ owner: "carl@acme.com", unlinked: [] }, "owner")).toBe(LINKED);
    expect(linkedWords({}, "owner")).toBe("");
  });

  it("keeps a changed or unavailable record out of the editor", async () => {
    vi.mocked(readDecisionForReview).mockResolvedValue(null);
    show({ review_actions: ["correct"] });
    await userEvent.click(screen.getByRole("button", { name: "Edit and confirm…" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(RECORD_UNREAD);
    expect(readDecisionForReview).toHaveBeenCalledWith({
      org: "dev",
      namespace: "team",
      memoryId: "m1",
      memoryKey: "decision:redis",
      contentSha256: SHA,
    });
    expect(screen.getByRole("button", { name: "Save and confirm" })).toBeDisabled();
    expect(screen.queryByLabelText("Owner")).toBeNull();
    expect(previewCorrection).not.toHaveBeenCalled();
    expect(reviewDecision).not.toHaveBeenCalled();
  });

  it("opens Edit and confirm… on Owner for a decision whose owner left", async () => {
    vi.mocked(readDecisionForReview).mockResolvedValue(RECORD);
    show({ review_actions: ["correct"] }, "meeting", () => {}, "active", { editFocus: "owner" });
    await userEvent.click(screen.getByRole("button", { name: "Edit and confirm…" }));
    await waitFor(() => expect(screen.getByLabelText("Owner")).toHaveFocus());
  });

  it("accepts a proposed revision at the text it shows, with the revision's id", async () => {
    const onReviewed = vi.fn();
    vi.mocked(reviewDecision).mockResolvedValue(result(false));
    show({ review_actions: ["confirm", "accept", "decline"] }, "meeting", onReviewed, "active", { revision: REVISION });
    expect(screen.getByText("Proposed revision from Cache review, said Nov 5, 2026")).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Accept…" }));
    const dialog = await screen.findByRole("dialog");
    expect(dialog).toHaveTextContent(ACCEPT_LINE);
    expect(within(dialog).getByRole("cell", { name: "Keep the session cache at 80 MB" })).toBeInTheDocument();
    await userEvent.click(within(dialog).getByRole("button", { name: "Accept" }));
    await waitFor(() =>
      expect(reviewDecision).toHaveBeenCalledWith({ org: "dev", namespace: "team" }, "m1", "accept", {
        ifMatch: SHA,
        proposedRevisionId: "pr1",
      }),
    );
    expect(toast).toHaveBeenCalledWith(ACCEPTED, "ok");
    expect(onReviewed).toHaveBeenCalledTimes(1);
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it("asks before declining a proposed revision, and sends no hash", async () => {
    vi.mocked(reviewDecision).mockResolvedValue(result(false));
    show({ review_actions: ["accept", "decline"] }, "chat", () => {}, "active", { revision: REVISION });
    await userEvent.click(screen.getByRole("button", { name: "Decline…" }));
    const dialog = await screen.findByRole("dialog");
    expect(dialog).toHaveTextContent(DECLINE_QUESTION);
    await userEvent.click(within(dialog).getByRole("button", { name: "Decline" }));
    await waitFor(() =>
      expect(reviewDecision).toHaveBeenCalledWith({ org: "dev", namespace: "team" }, "m1", "decline", {
        ifMatch: undefined,
        proposedRevisionId: "pr1",
      }),
    );
    expect(toast).toHaveBeenCalledWith(DECLINED, "ok");
  });

  it("keeps a refused accept's sentence in the dialog and sends nothing again", async () => {
    const stale = "The decision changed after this revision was proposed. Reload to review it again.";
    vi.mocked(reviewDecision).mockRejectedValue(
      new ApiError({
        status: 409,
        code: "PRECONDITION_FAILED",
        message: stale,
        detail: { reason: "proposed_revision_stale" },
      }),
    );
    show({ review_actions: ["accept", "decline"] }, "meeting", () => {}, "active", { revision: REVISION });
    await userEvent.click(screen.getByRole("button", { name: "Accept…" }));
    await userEvent.click(within(await screen.findByRole("dialog")).getByRole("button", { name: "Accept" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(stale);
    expect(reviewDecision).toHaveBeenCalledTimes(1);
  });

  it("shows a stale revision's Accept… closed with the served sentence, and keeps Decline…", async () => {
    const why = "The decision changed after this was proposed; decline it or edit the decision.";
    show(
      {
        review_actions: ["decline", "correct"],
        review_refusals: { accept: "proposed_revision_stale" },
        review_refusal_text: { accept: why },
      },
      "meeting",
      () => {},
      "active",
      { revision: { ...REVISION, stale: true } },
    );
    expect(screen.getByText(STALE_REVISION_LINE)).toBeInTheDocument();
    const accept = screen.getByRole("button", { name: "Accept…" });
    expect(accept).toHaveAttribute("aria-disabled", "true");
    expect(accept).toHaveAccessibleDescription(why);
    expect(screen.getByRole("button", { name: "Decline…" })).toBeEnabled();
    expect(screen.getByRole("button", { name: "Edit and confirm…" })).toBeInTheDocument();
  });

  it("names a masked revision's fields alone and offers neither action, saying why", () => {
    const open = "Open the decision to review its proposed revision.";
    show(
      {
        review_actions: ["decline"],
        review_refusals: { accept: "sensitive" },
        review_refusal_text: { accept: open },
      },
      "meeting",
      () => {},
      "active",
      { revision: REVISION, revisionMasked: true, compact: true },
    );
    expect(screen.getByRole("rowheader", { name: "Outcome" })).toBeInTheDocument();
    expect(screen.queryByText("Keep the session cache at 80 MB")).toBeNull();
    expect(screen.queryByRole("button", { name: "Accept…" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Decline…" })).toBeNull();
    expect(screen.getAllByText(open)).toHaveLength(1);
  });

  it("offers neither Accept… nor Decline… without a revision to name", () => {
    show({ review_actions: ["confirm", "accept", "decline"] });
    expect(screen.queryByRole("button", { name: "Accept…" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Decline…" })).toBeNull();
  });

  it.each([
    ["meeting", "in this transcript"],
    ["chat", "in this conversation"],
    ["email", "in this email thread"],
    ["issue", "in this issue thread"],
    ["document", "in this document"],
    ["recorded", null],
  ] as const)("asks before marking a %s decision wrong, and undoes the mark", async (origin, place) => {
    vi.mocked(reviewDecision).mockResolvedValue({ ...result(false), status: "rejected" });
    show({ review_actions: ["confirm", "reject"] }, origin);
    await userEvent.click(screen.getByRole("button", { name: "Mark as wrong…" }));
    const dialog = await screen.findByRole("dialog");
    expect(dialog).toHaveTextContent("Mark this decision as wrong? It leaves search");
    expect(dialog).not.toHaveTextContent("Undo is on the notice");
    if (place) expect(dialog).toHaveTextContent(`will not mine it again from this quote ${place}`);
    else expect(dialog).not.toHaveTextContent("mine");
    await userEvent.type(screen.getByLabelText(/Reason/), "Not decided here");
    await userEvent.click(screen.getByRole("button", { name: "Mark as wrong" }));
    await waitFor(() =>
      expect(reviewDecision).toHaveBeenCalledWith({ org: "dev", namespace: "team" }, "m1", "reject", {
        ifMatch: SHA,
        reason: "Not decided here",
      }),
    );
    expect(toast).toHaveBeenCalledWith(MARKED_WRONG, "ok", {
      action: expect.objectContaining({ label: "Undo" }),
    });
    const undo = vi.mocked(toast).mock.calls[0]?.[2]?.action;
    vi.mocked(reviewDecision).mockResolvedValue({ ...result(false), reopened: true });
    undo?.run();
    await waitFor(() =>
      expect(reviewDecision).toHaveBeenLastCalledWith({ org: "dev", namespace: "team" }, "m1", "withdraw", {
        ifMatch: undefined,
      }),
    );
  });

  it("offers Reopen on a decision marked wrong, which sends a withdraw", async () => {
    vi.mocked(reviewDecision).mockResolvedValue({ ...result(false), reopened: true });
    show({ review_actions: ["withdraw"] }, "meeting", () => {}, "rejected");
    expect(screen.queryByRole("button", { name: "Withdraw my confirmation" })).toBeNull();
    await userEvent.click(screen.getByRole("button", { name: "Reopen" }));
    await waitFor(() =>
      expect(reviewDecision).toHaveBeenCalledWith({ org: "dev", namespace: "team" }, "m1", "withdraw", {
        ifMatch: undefined,
      }),
    );
    expect(toast).toHaveBeenCalledWith(REOPENED, "ok");
    cleanup();
    vi.mocked(reviewDecision).mockResolvedValue({
      ...result(false),
      reopened: true,
      as_admin: true,
    });
    show({ review_actions: ["withdraw"] }, "chat", () => {}, "rejected");
    await userEvent.click(screen.getByRole("button", { name: "Reopen" }));
    await waitFor(() => expect(toast).toHaveBeenLastCalledWith(REOPENED_AS_ADMIN, "ok"));
  });

  // A person's edit after a mark leaves the decision active with the mark standing: the
  // withdraw offered takes the mark back and reopens nothing.
  it("names the withdraw of the caller's mark on an active decision and says it was withdrawn", async () => {
    vi.mocked(reviewDecision).mockResolvedValue(result(false));
    show({ review_actions: ["withdraw"], caller_review: "reject" });
    expect(screen.queryByRole("button", { name: "Withdraw my confirmation" })).toBeNull();
    await userEvent.click(screen.getByRole("button", { name: WITHDRAW_MARK }));
    await waitFor(() => expect(toast).toHaveBeenCalledWith(MARK_WITHDRAWN, "ok"));
    expect(toast).not.toHaveBeenCalledWith(REOPENED, "ok");
  });

  it("gives a viewer who may not edit the served sentence and a link for someone who can", async () => {
    const participant =
      "You attended this meeting, but fixing this decision needs write access to this namespace. Send its link to someone who can edit there.";
    const fields = {
      review_actions: ["confirm"],
      review_refusals: { correct: "writer_required", reject: "writer_required" },
      review_refusal_text: { correct: participant, reject: participant },
    };
    show({ ...fields, confirmation: UNCONFIRMED }, "meeting");
    await userEvent.hover(screen.getByRole("button", { name: "Mark as wrong…" }));
    expect(await screen.findByRole("tooltip")).toHaveTextContent(participant);
    // The decision waits: the Review queue pinned to it, where someone who can edit reviews it.
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: COPY_LINK }));
    const link = new URL(await navigator.clipboard.readText());
    expect(link.pathname).toBe("/admin/review_queue");
    expect(Object.fromEntries(link.searchParams)).toEqual({
      namespace: "team",
      tab: "meetings_chat",
      key: "decision:redis",
    });
    cleanup();
    show({ ...fields, review_refusal_text: { correct: WRITER, reject: WRITER } }, "recorded");
    expect(screen.queryByRole("button", { name: COPY_LINK })).toBeNull();
  });

  // The queue lists only a decision that waits: a confirmed one, or one whose meeting is gone,
  // would open an empty list there.
  it.each([
    ["a confirmed", { confirmation: { ...UNCONFIRMED, state: "confirmed" } }],
    ["a source-gone", { confirmation: UNCONFIRMED, source_gone: true }],
  ] as const)("links %s decision to the Memories page with it open", async (_which, facts) => {
    show({
      review_actions: [],
      review_refusals: { correct: "writer_required", reject: "writer_required" },
      review_refusal_text: { correct: WRITER, reject: WRITER },
      ...facts,
    });
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: COPY_LINK }));
    const link = new URL(await navigator.clipboard.readText());
    expect(link.pathname).toBe("/memories");
    expect(Object.fromEntries(link.searchParams)).toEqual({ namespace: "team", memory: "decision:redis" });
    expect(decisionLink("team", "decision:redis", false)).toBe(link.toString());
  });

  it.each(["meeting", "chat", "document", "recorded"] as const)(
    "says a %s decision's edit stays when its editor withdraws their confirmation",
    async (origin) => {
      vi.mocked(reviewDecision).mockResolvedValue(result(false));
      show({ review_actions: ["withdraw"], caller_review: "correct" }, origin);
      await userEvent.click(screen.getByRole("button", { name: WITHDRAW_EDIT_STAYS }));
      await waitFor(() => expect(toast).toHaveBeenCalledWith(WITHDRAWN_EDIT_STAYS, "ok"));
    },
  );

  it.each([
    ["decision_trust: review_records_unread (TimeoutError)", REVIEWS_UNREAD_LINE],
    ["decision_trust: review_records_over_cap", REVIEWS_OVER_CAP_LINE],
    ["decision_trust: item_facts_unread (TimeoutError)", ACTIONS_UNREAD_LINE],
    ["decision_trust: roles_unread", ACTIONS_UNREAD_LINE],
  ])("says a read that could not decide them (%s) instead of offering none", (note, line) => {
    show({ review_actions: [], review_refusals: {}, review_refusal_text: {}, degraded: [note] });
    expect(screen.getByText(line)).toBeInTheDocument();
    expect(screen.queryByRole("button")).toBeNull();
  });
});
