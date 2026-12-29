import type { DecisionBasis, DecisionOrigin } from "../api";
import { actorName } from "./grantSubject";

// The dashboard's words for a decision by where it came from. `chat` covers a chat thread
// and a channel-day alike, so its words name neither, and no chat product.

export interface OriginWords {
  /** The badge beside the decision's type. */
  badge: string;
  /** The word before the decision's date: a decision a discussion made is dated by when
   *  its outcome was said. */
  dated: "Said" | "Decided";
  /** What an unconfirmed decision's label says of where it came from. */
  from: string;
  /** What Confirm says: a discussion's confirm says the discussion decided it, as written,
   *  not that the person agrees. */
  confirmTip: string;
  /** What the Mark as wrong dialog asks: what a mark does for a decision from here. */
  markWrong: string;
  /** The item a decision was mined from, as a line names it: "this meeting". */
  item: string;
  /** The Review queue's chip for one item, before its title: "One meeting". */
  one: string;
}

const CONFIRM_RIGHT = "Confirm this decision is right, as written.";

/** The most orphaned decisions one decision.purge_orphaned takes and a worklist entry
 *  counts; past it the answer is `capped`. Here, not with the purge's call, so the
 *  assistant's worklist card names it without loading the Review queue's chunk. */
export const ORPHANS_MAX = 10_000;

/** What Mark as wrong… asks of a decision mined from `place`: the quote is never mined from
 *  that item again. */
function markWrong(place: string): string {
  return `Mark this decision as wrong? It leaves search, and Loom will not mine it again from this quote in ${place}. You or a namespace admin can reopen it from the decision.`;
}

/** The origins a decision is mined from: a meeting, a chat, an email thread, an issue
 *  thread or another document. Every one of them waits in the Review queue's Decisions
 *  tab until a person confirms it. */
export const MINED_ORIGINS = [
  "meeting",
  "chat",
  "email",
  "issue",
  "document",
] as const satisfies readonly DecisionOrigin[];
export type MinedOrigin = (typeof MINED_ORIGINS)[number];

export function isMined(origin: DecisionOrigin | null | undefined): boolean {
  return MINED_ORIGINS.some((mined) => mined === origin);
}

/** The origins of a decision a discussion made: a meeting, a chat, an email thread or an
 *  issue thread. A participant of one may ask to remove the decision. */
export const DISCUSSION_ORIGINS: readonly DecisionOrigin[] = ["meeting", "chat", "email", "issue"];

export function isDiscussion(origin: DecisionOrigin | null | undefined): boolean {
  return !!origin && DISCUSSION_ORIGINS.includes(origin);
}

export const ORIGIN_WORDS: Record<DecisionOrigin, OriginWords> = {
  meeting: {
    badge: "From a meeting transcript",
    dated: "Said",
    from: "from a meeting",
    confirmTip: "Confirm the meeting decided this, as written. It doesn't mean you agree.",
    markWrong: markWrong("this transcript"),
    item: "this meeting",
    one: "One meeting",
  },
  chat: {
    badge: "From a chat conversation",
    dated: "Said",
    from: "from a chat conversation",
    confirmTip: "Confirm the conversation decided this, as written. It doesn't mean you agree.",
    markWrong: markWrong("this conversation"),
    item: "this conversation",
    one: "One conversation",
  },
  email: {
    badge: "From an email thread",
    dated: "Said",
    from: "from an email thread",
    confirmTip: "Confirm the email thread decided this, as written. It doesn't mean you agree.",
    markWrong: markWrong("this email thread"),
    item: "this email thread",
    one: "One email thread",
  },
  issue: {
    badge: "From an issue thread",
    dated: "Said",
    from: "from an issue thread",
    confirmTip: "Confirm the issue thread decided this, as written. It doesn't mean you agree.",
    markWrong: markWrong("this issue thread"),
    item: "this issue thread",
    one: "One issue thread",
  },
  document: {
    badge: "From a document",
    dated: "Decided",
    from: "from a document",
    confirmTip: CONFIRM_RIGHT,
    markWrong: markWrong("this document"),
    item: "this document",
    one: "One document",
  },
  recorded: {
    badge: "Recorded",
    dated: "Decided",
    from: "recorded",
    confirmTip: CONFIRM_RIGHT,
    markWrong:
      "Mark this decision as wrong? It leaves search. You or a namespace admin can reopen it from the decision.",
    item: "this decision",
    one: "One decision",
  },
};

/** How a decision maker, an owner or a due date is known, as its badge words it. */
export const BASIS_WORDS: Record<DecisionBasis, string> = {
  stated: "From a quote",
  field: "From a tracker field · not confirmed",
  asserted: "Not confirmed",
  reviewed: "Confirmed by a person",
  self: "Recorded in the session that made it",
};

/** The actors the decision extractor writes under, as the server's `EXTRACTOR_ACTORS`
 *  (server/memory/domain/lineage.py) holds them: '' is a version written before versions
 *  carried an actor. A unit test holds the two equal. */
export const MINED_ACTORS: ReadonlySet<string> = new Set([
  "worker:knowledge-source-sync",
  "process:cli:decisions",
  "worker:code-pr-decisions",
  "",
]);

/** Who wrote a decision version, as History names it: the extractor's actors read "Mined by
 *  Loom", anyone else by name, as the review history names actors. */
export function changedByWords(actor: string): string {
  return MINED_ACTORS.has(actor) ? "Mined by Loom" : actorName(actor);
}

/** What a review record did, as the decision's review history words it. A withdraw of a
 *  mark reads "Reopened". */
export const REVIEW_ACTION_WORDS: Record<string, string> = {
  confirm: "Confirmed",
  correct: "Corrected",
  reject: "Marked wrong",
  withdraw: "Withdrew",
  cleared: "Cleared",
  process_checked: "Checked",
  needs_evidence: "Asked for evidence",
};
export const REOPENED_WORDS = "Reopened";
/** The words of a correction's text no longer kept (deleted, or past the retention window). */
export const TEXT_NOT_KEPT = "Text no longer kept";
