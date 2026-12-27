// The words a row's label is shown in: who else the row is hidden from, and why a removal
// no longer holds. The server names each reason (`LapseReason`); a reason a newer server
// adds is shown as it names it.
import type { LabelView } from "../api/labels";

/** Why a removal no longer holds, in a reader's words. */
export const LAPSE_WORDS: Record<string, string> = {
  everyone_revoked: "everyone grant revoked",
  public_revoked: "public grant revoked",
  audience_public_dropped: "public dropped from the repository's audiences",
  org_readable_cleared: "org-wide reading turned off",
  target_public: "made public",
  default_label_narrowed: "removed from the default label",
  namespace_erased: "namespace erased",
};

export const lapseWords = (reason: string): string => LAPSE_WORDS[reason] ?? reason.replaceAll("_", " ");

/** "Hidden from readers without: R, N (removal lapsed: everyone grant revoked)"; "Hidden
 *  from readers other than its person" for a person's row; null for a label that hides the
 *  row from nobody the reader could name. */
export function labelLine(label: LabelView | null | undefined): string | null {
  if (!label) return null;
  const lapsed = new Map(label.lapsed.map((l) => [l.namespace, l.reason] as const));
  const names = [...new Set([...label.namespaces, ...lapsed.keys()])].map((ns) => {
    const reason = lapsed.get(ns);
    return reason ? `${ns} (removal lapsed: ${lapseWords(reason)})` : ns;
  });
  if (names.length > 0) return `Hidden from readers without: ${names.join(", ")}`;
  return label.person_only ? "Hidden from readers other than its person" : null;
}

/** "{n} label namespaces you cannot read", in place of a title the caller does not read. */
export const unreadableLabels = (n: number): string => `${n} label namespace${n === 1 ? "" : "s"} you cannot read`;

/** "{n} cited items you cannot read". */
export const unreadableCited = (n: number): string => `${n} cited item${n === 1 ? "" : "s"} you cannot read`;

/** The title of a notice before a write that would be kept in its writer's own scope. */
export const KEPT_TITLE = "Kept in your own scope";

/** "Drawn from: A, B", the items a kept write draws on, named only to a writer every item's
 *  list admits (`withheld.items`); null when the server names none. */
export const keptItems = (items: readonly string[] | null | undefined): string | null =>
  items && items.length > 0 ? `Drawn from: ${items.join(", ")}` : null;

/** The line for an answer the reader is not served: one kept for its answerer, or one whose
 *  items the reader's check refuses. */
export const ANSWERED_PRIVATELY = "Answered privately: the answer holds something you may not read.";

/** A question panel's line for a question kept for its reader. */
export const QUESTION_KEPT =
  "Kept in your own scope: only you, the agents that act for you and the agent that asked read this question.";

/** A question panel's line for an answer kept with the question rather than as a decision. */
export const answerKeptLine = (inOwnScope: boolean): string =>
  inOwnScope
    ? "Kept in your own scope: readers of the question who do not act for you see that it was answered privately."
    : "Kept with the question, for its readers; no decision was recorded.";
