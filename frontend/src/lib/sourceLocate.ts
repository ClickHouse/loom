import { reasonWords } from "./sourceUnread";

/** A person erasure's active entry that holds a match's address; `whole` is false when it
 *  keeps out only the person's turns of a document that stays stored. */
export interface LocateHolder {
  entry_id: string;
  created_at: string;
  whole: boolean;
}

/** One document an entry names. A document in an item the caller is not admitted to
 *  answers `source`, `kind` and `listing_state` alone, its `state` empty. */
export interface LocateMatch {
  source: string;
  kind: string;
  state: string;
  address: string;
  reason: string;
  rule_id: string;
  holders: LocateHolder[];
  listing_state: string;
  seen_at: string;
}

export interface LocateUnrecognised {
  state: "unrecognised";
  message: string;
  kinds_not_reading: string[];
  /** The sources that run a spec and read no link pattern from it. */
  sources_without_pattern: string[];
}

/** One answered entry of `knowledge.source.locate`, in the order the entries were sent. */
export interface LocateEntry {
  entry: string;
  matches: LocateMatch[];
  more: boolean;
  unrecognised: LocateUnrecognised | null;
}

export interface LocateAnswer {
  entries: LocateEntry[];
}

/** The most entries one check sends (`LOCATE_MAX_ENTRIES` of the server); a test holds
 *  it equal to the server's. */
export const LOCATE_MAX_ENTRIES = 20;
/** The longest entry the server reads (`ENTRY_MAX_CHARS` of the server); a test holds it
 *  equal to the server's. */
export const ENTRY_MAX_CHARS = 2048;

/** Each state the server answers (`LocateState` of `server.knowledge.domain.source_locate`),
 *  in its order, in words; a test holds the keys equal to the server's. */
export const LOCATE_STATE_WORDS = {
  indexed: "Indexed",
  excluded: "Excluded",
  retired: "Retired",
  pending: "Waiting for confirmation",
  withheld: "Withheld",
  not_seen: "Not seen by the last listing",
} as const;

/** What a match's `reason` reads as beside its state: a person erasure, a missing listing
 *  row, a stale access list, a copy no worker verified in time, a deletion clock past its
 *  bound, else the unread reason's words or the removal's cause. */
const OWN_REASON_WORDS: Record<string, string> = {
  person: "kept out by a person erasure",
  not_listed: "no listing recorded it",
  acl_stale: "its access list is stale",
  unverified_copy: "no worker verified its source in time",
  stale_copy: "older than its source allows, due for deletion",
  deletion: "its source's deletion clock is past its bound",
};

export const NOT_ADMITTED = "In an item you are not admitted to";
export const MORE_MATCH = "More documents match; give a document's address to see it alone.";
export const KINDS_NOT_READING = "Source kinds whose link forms do not read it:";
export const SOURCES_WITHOUT_PATTERN = "Sources with no link pattern:";

/** A state in words; one the dashboard does not know shows as itself. */
export function stateWords(state: string): string {
  return (LOCATE_STATE_WORDS as Record<string, string>)[state] ?? state;
}

/** A reason in words; '' for none. */
export function locateReasonWords(reason: string): string {
  if (!reason) return "";
  return OWN_REASON_WORDS[reason] ?? reasonWords(reason);
}

/** A match as one line of words, never more than the answer sent: the state and its reason,
 *  or for an item the caller is not admitted to, that and its source. A reason whose words
 *  repeat the state's, as `pending_notice` does `pending`'s, is left out. */
export function matchLine(match: LocateMatch): string {
  if (!match.state) return match.source ? `${NOT_ADMITTED} (${match.source})` : NOT_ADMITTED;
  const state = stateWords(match.state);
  const why = locateReasonWords(match.reason);
  return why && why.toLowerCase() !== state.toLowerCase() ? `${state}: ${why}` : state;
}

/** A holder as its id and date, and whether it keeps out only the person's turns. */
export function holderLine(holder: LocateHolder): string {
  const date = holder.created_at ? holder.created_at.slice(0, 10) : "date unknown";
  return `Entry ${holder.entry_id}, ${date}${holder.whole ? "" : ", the person's turns only"}`;
}

/** The entries of a pasted list: one a line, trimmed, blank lines left out, in order. */
export function entriesOf(text: string): string[] {
  return text
    .split(/\r?\n/)
    .map((line) => line.trim())
    .filter((line) => line.length > 0);
}
