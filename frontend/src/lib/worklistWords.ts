// The words of the worklist card's notes and cut list, and of the audit card's Over time window.
import type { WorklistKind } from "../api";
import { fmtInt } from "./format";

export const LIST_ALL = "List all";
export const RETRY = "Retry";

/** The buttons' accessible names: a card can hold one for each kind. */
export const listAllName = (label: string) => `${LIST_ALL}: ${label}`;
export const retryName = (label: string) => `${RETRY}: ${label}`;

/** How many of a kind wait, as the server counted them: a capped kind's total is a floor. */
export const totalWords = (kind: Pick<WorklistKind, "total" | "capped">) =>
  kind.capped ? `at least ${fmtInt(kind.total)}` : fmtInt(kind.total);

/** `n` is the rows on screen; `total` is `totalWords`. */
export const showing = (n: number, total: string) => `Showing ${fmtInt(n)} of ${total}`;

/** A kind listed at the op's largest limit with more waiting: no read reaches the rest.
 *  `except` is what a kind's count holds that no list shows the caller: the card cannot
 *  tell whether the rest holds any, and settling the listed rows lists none of it. */
export const showingFirst = (n: number, total: string, except?: string) =>
  `Showing the first ${fmtInt(n)} of ${total}. Settle these to list the rest${except ? `, except ${except}` : ""}.`;

export const REST_UNREAD = "The rest could not be read.";

/** The card's status line for an answer that lists nothing and carries a note. */
export const NOTHING_IN_WHAT_WAS_READ = "Nothing waits in what was read.";

/** The end of the card's live line for an answer that carries a note. */
export const PART_MISSING = "part of the answer is missing";

/** The state of a draft an admin has not decided: a drafted answer, a suite's draft cases. */
export const WAITING_FOR_REVIEW = "Waiting for review";

/** The publication requests naming the caller, each named by its person, and the caller's
 *  requests a holder declined, each named by its target: their headings and facts. */
export const PUBLICATION_REQUESTS = "Publication requests";
export const PUBLICATION_DECLINED = "Declined publications";
export const ASKS_TO_PUBLISH = "asks you to publish a memory kept private for them";
export const ASKED_TO_PUBLISH = "your request to publish a memory there";
export const DECLINED = "Declined";

/** The memories that read for nobody, as an item of their label left Loom, and the memories
 *  kept for people who left: their headings and facts. The card deletes neither: `loom
 *  worklist` prints the command that deletes each memory. */
export const ITEMS_GONE = "Memories whose items left";
export const KEPT_FOR_PEOPLE_WHO_LEFT = "Memories kept for people who left";
export const READS_FOR_NOBODY = "reads for nobody";
export const PERSON_LEFT = "Person left";
export const keptCount = (n: number) => `${fmtInt(n)} ${n === 1 ? "memory" : "memories"} kept`;

/** The two lists of the Review queue's Suggestions tab, headed on the Worklist card as on
 *  the tab: what agents ask a person to change, and what Loom suggested from coding sessions. */
export const CHANGES_ASKED = "Changes agents ask for";
export const LOOM_SUGGESTED = "Kinds and links Loom suggested";

/** What a suggestion a list counts and does not show is, on the tab and on the card: it
 *  names a memory the caller cannot read, or one that changed or left since the suggestion
 *  was made. The card says it of its count, with no number of its own. */
export const NOT_SHOWN = "you cannot read or that changed since";
export const SUGGESTIONS_NOT_SHOWN = `suggestions that name memories ${NOT_SHOWN}`;

/** The line under a kind whose rows are every one a read shows the caller and fewer than
 *  its count: what else the count holds. */
export const countIncludes = (unlisted: string) => `The count includes ${unlisted}.`;

/** The line under the suggestions where List all lists none of a count above the `scan`
 *  newest its read examines: what those are, and that the tab, which reads on from where a
 *  page stops, reaches the older ones. The link under it opens that tab. The scan prints
 *  ungrouped, as the tab's own line prints its count. */
export const newestNotShown = (scan: number) =>
  `The newest ${scan} suggestions name memories ${NOT_SHOWN}. ` +
  "The Review queue's Suggestions tab reads the older ones.";
export const OPEN_SUGGESTIONS = "Open the suggestions in the Review queue";

/** The kind of the regression suites whose draft cases wait: its heading, and the
 *  accessible name of a row's link to its suite. */
export const SUITE_DRAFTS = "Draft suite cases";
export const openSuiteName = (suite: string) => `Open the suite ${suite} on Regression suites`;

/** The audit card's second select: its label, its accessible name and an option. */
export const OVER_TIME = "Over time";
export const OVER_TIME_WINDOW = "Over time window";
export const daysLabel = (n: number) => `${fmtInt(n)} days`;
