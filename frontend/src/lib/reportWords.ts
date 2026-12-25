import type { ReportDetail, ReportKind, ReportRow, ReportState } from "../api/reports";
import { utcDate } from "./format";

// The words for a problem report's kind and state, in one module for every surface that
// shows a report.

export const KIND_LABEL: Record<ReportKind, string> = {
  missing: "Missing",
  incorrect: "Incorrect",
  outdated: "Outdated",
  remove: "Removal request",
};

export const STATE_LABEL: Record<ReportState, string> = {
  open: "Open",
  taken: "Taken",
  needs_evidence: "Needs evidence",
  resolved: "Resolved",
  dismissed: "Dismissed",
};

/** How a state is drawn. A state is about attention, never about truth: what waits on the
 *  reporter warns, what waits on a maintainer is information, and a closed report is
 *  neutral, whichever way it closed. */
const STATE_TONE: Record<ReportState, "neutral" | "info" | "warning"> = {
  open: "info",
  taken: "info",
  needs_evidence: "warning",
  resolved: "neutral",
  dismissed: "neutral",
};

/** The states of a report that still waits on someone. */
export const OPEN_STATES: readonly ReportState[] = ["open", "taken", "needs_evidence"];

/** Why a control of an opened report is unavailable while a write to the report runs. */
export const WRITING = "Wait for the change that is being made.";

/** The server can name an empty writer. An omitted identity cannot locate a particular memory. */
export function hasReportedWriter(report: ReportDetail): boolean {
  return (
    report.target_kind === "memory" &&
    report.target_readable !== false &&
    typeof report.target_agent === "string" &&
    report.target_agent !== "*" &&
    !!report.target_user_id &&
    !!report.target_session_id
  );
}

/** What an opened report says after an update found it at another version. */
export const CHANGED_ELSEWHERE = "This report changed elsewhere. Check it and try again.";

// The corrections opened on a report, as the opened report lists them.
export const CORRECTIONS_HEADING = "Corrections";
/** No correction, to a caller who reads the namespace's; and to one who reads only their own. */
export const NO_CORRECTION = "No correction was opened on this report.";
export const NO_CORRECTION_OF_MINE = "You have opened no correction on this report.";
export const CORRECTIONS_UNREAD = "The corrections could not be read.";
/** Beside the link that lists the rest, when the report has more corrections than are shown. */
export const newestShown = (n: number) => `Showing the newest ${n}`;
/** Beside the same link, when the stretch of the list the server read held none of the report's. */
export const NONE_NEWEST = "None among the newest corrections";
export const LIST_ALL = "List all";
/** What the dismiss form and the resolve dialog say while a listed correction is open. */
const CORRECTION_OPEN = "A correction is open on this report.";
export const RESOLVE_LEAVES_OPEN = `${CORRECTION_OPEN} Resolving the report does not close it.`;
export const DISMISS_LEAVES_OPEN = `${CORRECTION_OPEN} Dismissing the report does not close it.`;

// The reflection kind of a report's evidence.
export const REFLECTION = "Reflection";
export const REFLECTION_ID = "Reflection id";

// The note a resolve carries.
export const RESOLVE_NOTE = "Note (optional)";
export const RESOLVE_NOTE_HINT = "Shown to the reporter with the resolution.";

// The action of an opened report that starts a regression suite case, and its picker.
export const ADD_SUITE_CASE = "Add a suite case…";
export const SUITE_CASE_TITLE = "Add a suite case";
export const SUITE_CASE_DESCRIPTION =
  "The suite's page opens with a new case that names this report. Nothing is saved until you publish.";
export const SUITE_FIELD = "Suite";
export const OPEN_SUITE = "Open suite";
export const NO_SUITE = "This namespace has no regression suite.";
export const OPEN_SUITES_PAGE = "Open Regression suites";
export const SUITES_UNREAD = "The suites could not be read.";
export const SUITE_CASE_RELEASE_BEHIND =
  "This server is a release behind and cannot add a suite case yet. Try again after the upgrade.";

/** The filter to the reports the caller filed. */
export const FILED_BY_ME = "Filed by me";

/** What the report dialog says when the report it files cites a schema check result. */
export const CITES_CHECK_RESULT = "This report cites the schema check result on screen.";

/** A value this build has no words for is shown as the server sends it. */
export const kindLabel = (kind: string) => (KIND_LABEL as Record<string, string>)[kind] ?? kind;
export const stateLabel = (state: string) => (STATE_LABEL as Record<string, string>)[state] ?? state;
export const stateTone = (state: string) =>
  (STATE_TONE as Record<string, "neutral" | "info" | "warning">)[state] ?? "neutral";

/** What stands where a report shows no item, or null when it shows one: the report has no
 *  target, or it is about a document whose address the server did not serve this caller. */
export function noItemWords(report: Pick<ReportRow, "target_kind" | "target_key">): string | null {
  if (!report.target_kind) return "No memory or document linked";
  if (report.target_kind === "document" && !report.target_key) return "A document that is not shown to you";
  return null;
}

/** The item a report is about, as its row in the Reports list names it. */
export function reportItem(
  report: Pick<ReportRow, "kind" | "target_kind" | "target_key" | "remove_what" | "target_discussion"> & {
    cited_document?: string;
  },
): string {
  if (report.kind === "remove") return [removalAsk(report), report.target_key].filter(Boolean).join(" · ");
  if (!report.target_kind) return "Read report";
  return noItemWords(report) ?? report.target_key ?? "";
}

/** A report where another surface names it: its kind and its item ("Incorrect:
 *  policy/refund-window"), or its kind alone for a report with no target. */
export function reportName(
  report: Pick<ReportRow, "kind" | "target_kind" | "target_key" | "remove_what" | "target_discussion">,
): string {
  const kind = kindLabel(report.kind);
  return report.target_kind || report.kind === "remove" ? `${kind}: ${reportItem(report)}` : kind;
}

// A removal request: a participant asks the namespace's admins to remove a meeting, a
// thread (a chat, issue, change request or email thread) or a page that names who wrote its
// blocks, or their words in it.

type RemovalItem = Pick<ReportDetail, "target_kind" | "target_key" | "cited_document" | "target_discussion">;

/** A removal request's item by what the server says its document is, as Ask to remove
 *  names it: a chat, issue, change request or email thread is a thread. */
const REMOVAL_NOUN: Partial<Record<string, string>> = { meeting: "meeting", chat: "thread", page: "page" };

/** What a removal request's item is: as the server says of its document; else a Slack
 *  address, or the Slack document a decision cites (served to its admins only), names a
 *  thread. Any other item may be a meeting or a thread, so both are named. */
export function removalNoun(report: RemovalItem): string {
  const named = REMOVAL_NOUN[report.target_discussion ?? ""];
  if (named) return named;
  const address = report.target_kind === "document" ? report.target_key : report.cited_document;
  return address?.startsWith("slack://") ? "thread" : "meeting or thread";
}

/** What a removal request asks, as its row says it: "remove my words", "remove this meeting". */
export function removalAsk(report: Pick<ReportDetail, "remove_what"> & RemovalItem) {
  return report.remove_what === "my_words" ? "remove my words" : `remove this ${removalNoun(report)}`;
}

/** Ends the requester's line once an erasure of their words resolved the request, whether
 *  or not a legal hold kept anything: the one line that names a hold. `loom reports` prints
 *  it too, in the same bytes (tests/unit/test_cli_reports.py). */
export const HOLD_COPIES_CLAUSE =
  "Copies a legal hold keeps in the namespaces this erasure covered are removed when the hold is released.";

/** What the requester reads of a removal request: what was done and when, or why it was
 *  declined; null while nothing was, and for a request whose removal was cancelled. A
 *  being-removed line is dated by the version that took it, a done line by the one that
 *  resolved it. "Removed" is said only once Loom removed the item, which is when the
 *  server resolves the request; an exclusion is out of search and agents, not removed. */
export function requesterOutcome(
  report: Pick<ReportDetail, "kind" | "state" | "resolution_action" | "updated_at"> & RemovalItem,
): string | null {
  const action = report.resolution_action;
  if (report.kind !== "remove" || !action) return null;
  const date = utcDate(report.updated_at);
  const noun = removalNoun(report);
  if (report.state === "dismissed") return action.kind === "declined" ? `Declined: ${action.reason ?? ""}` : null;
  if (report.state === "taken") {
    if (action.kind === "speaker_erasure") return `Your words are being removed (started ${date}).`;
    if (action.kind === "rule_added" || action.kind === "deleted_for_good")
      return `This ${noun} is being removed from Loom (started ${date}).`;
    return null;
  }
  if (report.state !== "resolved") return null;
  if (action.kind === "speaker_erasure") return `Your words were removed from Loom. ${HOLD_COPIES_CLAUSE}`;
  if (action.kind === "deleted_for_good") return `Done: this ${noun} was removed from Loom on ${date}.`;
  if (action.kind === "rule_added")
    return `Done: this ${noun} was removed from Loom and won't be read again (${date}).`;
  if (action.kind === "excluded") return `Done: this ${noun} is out of Loom's search and agents (${date}).`;
  return null;
}

// The Ask to remove dialog.
export const ASK_TO_REMOVE = "Ask to remove…";
export const ASK_TO_REMOVE_TITLE = "Ask a namespace admin to remove this";
export const keepOutChoice = (noun: string) => `Keep this ${noun} out of Loom`;
export const REMOVE_MY_WORDS = "Remove my words from Loom";
export const REQUEST_NOTE = "Note (optional)";
export const REQUEST_GOES_TO = "Your request goes to this namespace's admins with your name and email.";
export const SEND_REQUEST = "Send request";
export const REQUEST_SENT = "Request sent. You'll see what happens under Reports you filed.";
export const OPEN_REPORTS_FILED = "Open Reports you filed";

// What an admin does about a removal request on the opened report, naming the erasure of a
// person's words and items by its label and the namespace it covers.
export const startPersonPreview = (namespace: string) => `Preview their words and items in ${namespace}`;
export const NO_VERIFIED_EMAIL =
  "This person has no verified email in Loom. Add their email or Slack member ID in the preview.";
export const DECLINE = "Decline…";
export const DECLINE_REASON = "Why is this declined?";
export const DECLINE_HINT = "Shown to the person who asked.";
export const SEND_DECLINE = "Decline request";
export const doneByErasure = (namespace: string) => `Done by an erasure of their words and items in ${namespace}…`;
export const PICK_ERASURE = "Erasure of a person's words and items";
export const NO_SPEAKER_ERASURE = "No erasure of a person's words and items covers this namespace.";
/** The search for the namespace's speaker erasures stopped after the org's `read` newest. */
export const olderErasuresUnread = (read: number) =>
  `Only the organization's ${read.toLocaleString("en-US")} newest erasures were read; an older one is not listed.`;
export const takenUntilRemoved = (noun: string) => `Taken: it resolves when Loom has removed the ${noun}.`;
export const TAKEN_BY_ERASURE = "Taken by the erasure: it resolves when the erasure finishes";
