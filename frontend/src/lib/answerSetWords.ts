// The words of an answer's namespace set: Ask AI's "Reads:" chip and its popover, the note
// under an answer, and a namespace's Answers tab.

/** The chip's tooltip and the popover's name. */
export const ANSWER_SET_LABEL = "Namespaces this answer reads";
/** The chip once both reads answered: the home's title, and how many more an answer reads. */
export const ANSWER_SET_READS = (title: string, more: number): string =>
  more ? `Reads: ${title} +${more}` : `Reads: ${title}`;
/** The chip while nothing is chosen, so an ask sends no set. */
export const ANSWER_SET_READS_DEFAULT = "Reads: default set";
/** The popover's home row, ticked and fixed. */
export const ANSWER_SET_HOME = (title: string): string => `${title} (this namespace)`;
export const ANSWER_SET_FILTER = "Filter namespaces";
export const ANSWER_SET_NO_MATCH = "No namespace matches.";
export const ANSWER_SET_LOADING = "Loading namespaces…";
export const ANSWER_SET_READ_FAILED = "Couldn't load namespaces; answering from the default set.";
/** The bound one answer reads, the home namespace counted. */
export const ANSWER_SET_LIMIT = (limit: number): string => `Up to ${limit} namespaces, this one included.`;
export const ANSWER_SET_USE_DEFAULT = "Use default";
/** A server a release behind, which reads no namespace but the home one. */
export const ANSWER_SET_HOME_ONLY = "This server reads the home namespace only.";
/** Under an answer that a server a release behind answered, though namespaces were sent. */
export const ANSWER_READ_HOME_ONLY = "This answer read the home namespace only.";
export const ANSWER_SET_UNREAD =
  "Some namespaces in this answer's set were not read: you cannot read them, or they do not exist.";
export const ANSWERS_TAB_HELP =
  "Namespaces an answer here reads when the question names none. Each reader sees only the ones they can read.";
/** Beside a stored member of the default set that the caller's namespaces do not list. */
export const ANSWERS_TAB_NOT_LISTED = "not in your namespaces";
/** The Answers tab while the namespaces the caller reads could not be read. */
export const ANSWERS_TAB_LIST_FAILED = "Couldn't load the namespaces you read; reload the page to try again.";
/** The Answers tab of a caller who does not administer the subject, to whom `namespace.get`
 *  serves only the members they read. */
export const ANSWERS_TAB_ADMIN_ONLY = (kind: "namespace" | "collection"): string =>
  `Only an admin of the ${kind} changes this set.`;
