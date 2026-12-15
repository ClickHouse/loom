import type { DecisionOrigin } from "../api";

// The dashboard's words for a decision by where it came from. `chat` covers Slack threads
// and channel-days alike, so its words name neither.

export interface OriginWords {
  /** The badge beside the decision's type. */
  badge: string;
  /** The word before the decision's date: a meeting or chat decision is dated by when its
   *  outcome was said. */
  dated: "Said" | "Decided";
}

export const ORIGIN_WORDS: Record<DecisionOrigin, OriginWords> = {
  meeting: { badge: "From a meeting transcript", dated: "Said" },
  chat: { badge: "From Slack", dated: "Said" },
  document: { badge: "From a document", dated: "Decided" },
  recorded: { badge: "Recorded", dated: "Decided" },
};
