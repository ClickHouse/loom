// The words a row's label is shown in: who else the row is hidden from, why a removal no
// longer holds, and what a save drawn from restricted items says before it is sent and once
// it is kept. The server names each reason (`LapseReason`); a reason a newer server adds is
// shown as it names it.
import type { LabelView, OutcomeAnswer, Withheld } from "../api/labels";
import { andList, fmtCount, fmtInt } from "./format";
import { isPersonalCollection } from "./namespace";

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

/** "Drawn from: A, B", the items a kept write draws on (`withheld.items`) or a refusal of
 *  text drawn from restricted items names, each named only to a writer every item's list
 *  admits, and "and N more" for those `total` counts past them; null when the server names
 *  none. */
export function drawnFromLine(items: readonly string[] | null | undefined, total?: number | null): string | null {
  if (!items || items.length === 0) return null;
  const more = (total ?? 0) - items.length;
  return `Drawn from: ${items.join(", ")}${more > 0 ? ` and ${fmtInt(more)} more` : ""}`;
}

/** The line for an answer the reader is not served: one kept for its answerer, or one whose
 *  items the reader's check refuses. */
export const ANSWERED_PRIVATELY = "Answered privately: the answer holds something you may not read.";

/** A question panel's line for a question kept for its reader. */
export const QUESTION_KEPT =
  "Kept in your own scope: you, the agents that act for you and the agent that asked read this question.";

/** A question panel's line for an answer kept with the question rather than as a decision. */
export const answerKeptLine = (inOwnScope: boolean): string =>
  inOwnScope
    ? "Kept in your own scope: readers of the question who do not act for you see that it was answered privately."
    : "Kept with the question, for its readers; no decision was recorded.";

/** The items a notice names at most; the rest are counted. */
const ITEMS_NAMED = 3;

/** The notice before a save that would be kept in the writer's own scope, naming the items
 *  only when the server names them to the writer (`withheld.items`). */
export function keptSaveNotice(withheld: Withheld, namespace: string): string {
  const items = withheld.items ?? [];
  if (items.length === 0)
    return `Saves privately, for you only: it draws on items that not every reader of ${namespace} may open.`;
  // The server names at most `write_label_max_items` and counts them all in `items_total`.
  const shown = items.slice(0, ITEMS_NAMED);
  const more = Math.max(withheld.items_total ?? items.length, items.length) - shown.length;
  const named = more > 0 ? [...shown, `${fmtInt(more)} more`] : shown;
  return `Saves privately, for you only: it draws on ${andList(named)}, which not every reader of ${namespace} may open.`;
}

/** The save that stores a write for the readers its items admit (`per_item_outcome: labelled`). */
export const SAVE_LABELLED = "Save for readers its items admit";
export const publishTo = (namespace: string): string => `Publish to ${namespace}…`;
export const REQUEST_PUBLICATION = "Request publication…";

/** The drawer's line for a row kept in the caller's own scope. A row kept in a personal
 *  collection has no target of its own, so its line names none. */
export const keptRowLine = (namespace: string): string =>
  isPersonalCollection(namespace)
    ? "Kept in your own scope: it draws on items that not everyone may open."
    : `Kept in your own scope: not every reader of ${namespace} may open the items it draws on.`;

/** What a stored write's own answer says of where it went, once it is drawn from restricted
 *  items: kept in the writer's own scope, stored for the readers its items admit, and how
 *  many readers of `namespace` that leaves out; null for a write no such item draws on. */
export function savedOutcomeLine(answer: Partial<OutcomeAnswer>, namespace: string): string | null {
  if (answer.withheld?.kept_in) return keptRowLine(namespace);
  if (answer.withheld) return `Saved for the readers of ${namespace} that every item's list admits.`;
  const n = answer.withheld_from_readers;
  if (!n) return null;
  return `Saved for the readers its items admit: ${fmtCount(n, "reader")} of ${namespace} will not see it.`;
}

/** The drawer's share of a row kept in the caller's own scope (`label.can_share`). */
export const SHARE_KEPT = "Share with readers its items admit";

/** What a share would do, from its dry run: how many readers of the target the items' lists
 *  leave out; the readers the lists admit when they cannot be counted (`withheld` in place
 *  of a count); every reader when the lists leave none out (the server omits a count of 0). */
export function shareCountLine(answer: OutcomeAnswer, namespace: string): string {
  const n = answer.withheld_from_readers;
  if (n) return `${fmtCount(n, "reader")} of ${namespace} will not see it; the others will.`;
  if (answer.withheld) return `Shares with the readers of ${namespace} that every item's list admits.`;
  return `Every reader of ${namespace} will see it.`;
}

/** Users → Bots: the platform admin's flag that attributes a bot's writes to the per-item
 *  reads made for their own delegating person and audience alone. */
export const KEEPS_CONTEXTS_APART = "Keeps contexts apart";
/** What the flag costs, as `loom bot create --isolates-contexts` prints it. */
export const KEEPS_CONTEXTS_APART_COST =
  "Writes are attributed only within the delegating person and audience that read; declare it only for a bot whose host keeps those contexts apart.";
/** A save of a bot's flags registers it again, which ends its tokens. */
export const BOT_SAVE_ENDS_TOKENS =
  "Saving ends this bot's current tokens; its clients sign in again with its credentials.";
export const BOT_SAVE_JOURNALLED = "The change is recorded in the governance journal.";
