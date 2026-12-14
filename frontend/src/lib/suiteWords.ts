// The words of the Regression suites page for a past revision, the draft details, the
// dismissal of drafts and the shared collection it reads. The kinds' words are apart, in
// `suiteCaseWords.ts`, which a review loads without this page.
import { fmtInt } from "./format";

const drafts = (n: number) => `${fmtInt(n)} ${n === 1 ? "draft" : "drafts"}`;

/** Whose suites the page shows when it reads a shared collection: the collection's title,
 *  or its address until the title is read. */
export const suitesOf = (name: string) => `Regression suites of ${name}.`;

export const REVISION = "Revision";
/** The suite's newest revision among the select's items. */
export const currentRevision = (n: number) => `${fmtInt(n)} (current)`;
export const showingNewest = (listed: number) => `Showing the newest ${fmtInt(listed)} revisions.`;
export const SHOW_OLDER = "Show older";
export const readOnlyRevision = (n: number, current: number) =>
  `Revision ${fmtInt(n)} of ${fmtInt(current)}. Read-only.`;
export const BACK_TO_CURRENT = "Back to the current revision";
export const noRevision = (n: number) => `This suite has no revision ${fmtInt(n)}.`;
export const revisionUnread = (n: number) => `Revision ${fmtInt(n)} could not be read.`;

export const DETAILS = "Details";
export const detailsOf = (caseId: string) => `Details: ${caseId}`;
export const selectDraft = (caseId: string) => `Select ${caseId}`;
export const SELECT_ALL = "Select all";
export const selectedCount = (n: number) => `${fmtInt(n)} selected`;
export const DISMISS_SELECTED = "Dismiss selected…";
export const dismissTitle = (n: number) => `Dismiss ${drafts(n)}?`;
export const DISMISS_WARNING = "A dismissed draft cannot be brought back.";

/** The most drafts one dismissal names: the bound of `case_ids` on the op. */
export const MAX_DISMISSED = 200;
export const TOO_MANY_SELECTED = `Select at most ${fmtInt(MAX_DISMISSED)} drafts.`;

export const draftsDismissed = (n: number) => `${drafts(n)} dismissed.`;
/** The server found fewer pending drafts than the dismissal named. */
export const draftsPartlyDismissed = (dismissed: number, sent: number) =>
  `${fmtInt(dismissed)} of ${drafts(sent)} dismissed. ${fmtInt(sent - dismissed)} had already been added or dismissed.`;
export const NOTHING_DISMISSED = "Nothing was dismissed.";
