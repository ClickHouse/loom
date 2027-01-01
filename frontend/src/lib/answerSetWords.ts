// The words of an answer's namespace set: Ask AI's "Reads:" chip and its popover, the note
// under an answer, and a namespace's Answers tab. The filter's label, its no-match line and
// the line under a cut list are also those of the erasure dialogs' group of namespaces
// (`views/admin/NamespaceChecks`). A line about the home itself names its kind, so a
// collection is never called a namespace. Nothing here imports the Library's collection
// helpers, so the chat and the settings save load these words without them.
import { ApiError } from "./errors";
import { fmtInt } from "./format";
import { isCollectionName } from "./namespace";

/** What the home of a set is: the namespace or collection an answer there always reads. */
export type HomeKind = "namespace" | "collection";

/** Whether `home` is a collection or a namespace, for the lines that name it. */
export const homeKind = (home: string): HomeKind => (isCollectionName(home) ? "collection" : "namespace");

/** The chip's tooltip and the popover's name. */
export const ANSWER_SET_LABEL = "Namespaces this answer reads";
/** The chip once every read answered: the home's title, and how many more an answer reads. */
export const ANSWER_SET_READS = (title: string, more: number): string =>
  more ? `Reads: ${title} +${more}` : `Reads: ${title}`;
/** The chip while nothing is chosen, so an ask sends no set. */
export const ANSWER_SET_READS_DEFAULT = "Reads: default set";
/** The popover's home row, ticked and fixed. */
export const ANSWER_SET_HOME = (title: string, kind: HomeKind): string => `${title} (this ${kind})`;
export const ANSWER_SET_FILTER = "Filter namespaces";
export const ANSWER_SET_NO_MATCH = "No namespace matches.";
/** Under a group cut to its first names (`shownNames`). */
export const ANSWER_SET_MORE = (more: number): string => `${fmtInt(more)} more not shown. Filter to find them.`;
export const ANSWER_SET_LOADING = "Loading namespaces…";
export const ANSWER_SET_READ_FAILED = "Couldn't load namespaces; answering from the default set.";
/** A person who reads more collections than the list holds (`listed`): a set picked from
 *  part of them could leave out a default member past the list. */
export const ANSWER_SET_TOO_MANY = (listed: number): string =>
  `You read more than ${fmtInt(listed)} collections; answering from the default set.`;
/** The bound one answer reads, the home counted. */
export const ANSWER_SET_LIMIT = (limit: number, kind: HomeKind): string =>
  `Up to ${limit} namespaces, this ${kind} included.`;
/** The limit a refusal of too many namespaces names (422 `namespaces_over_limit`: an ask's
 *  set, or a default set written); null for any other error. */
export function overLimit(e: unknown): number | null {
  if (!(e instanceof ApiError) || e.detail.reason !== "namespaces_over_limit") return null;
  return typeof e.detail.limit === "number" ? e.detail.limit : null;
}
export const ANSWER_SET_USE_DEFAULT = "Use default";
/** A server a release behind, which reads nothing but the home. */
export const ANSWER_SET_HOME_ONLY = (kind: HomeKind): string => `This server reads the home ${kind} only.`;
/** Under an answer that a server a release behind answered, though namespaces were sent. */
export const ANSWER_READ_HOME_ONLY = (kind: HomeKind): string => `This answer read the home ${kind} only.`;
export const ANSWER_SET_UNREAD =
  "Some namespaces in this answer's set were not read: you cannot read them, or they do not exist.";
export const ANSWERS_TAB_HELP =
  "Namespaces an answer here reads when the question names none. Each reader sees only the ones they can read.";
/** Beside a stored member of the default set that the caller's namespaces do not list. */
export const ANSWERS_TAB_NOT_LISTED = "not in your namespaces";
/** The Answers tab of an admin who reads more collections than the list holds (`listed`):
 *  a stored collection past the list is not marked, since they may read it. */
export const ANSWERS_TAB_TOO_MANY = (listed: number): string =>
  `Only the first ${fmtInt(listed)} collections you read are listed here.`;
/** The Answers tab while the namespaces the caller reads could not be read. */
export const ANSWERS_TAB_LIST_FAILED = "Couldn't load the namespaces you read; reload the page to try again.";
/** The Answers tab of a caller who does not administer the subject, to whom `namespace.get`
 *  serves only the members they read. */
export const ANSWERS_TAB_ADMIN_ONLY = (kind: HomeKind): string => `Only an admin of the ${kind} changes this set.`;
