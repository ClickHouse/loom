import type { DecisionOrigin } from "../api";

// The dashboard's words for a decision by where it came from. `chat` covers Slack threads
// and channel-days alike, so its words name neither.

export interface OriginWords {
  /** The badge beside the decision's type. */
  badge: string;
}

export const ORIGIN_WORDS: Record<DecisionOrigin, OriginWords> = {
  meeting: { badge: "From a meeting transcript" },
  chat: { badge: "From Slack" },
  document: { badge: "From a document" },
  recorded: { badge: "Recorded" },
};
