/** One item a source's last complete full listing did not read, or one keep-out line: reason
 *  `excluded`, rule `person`, no address, and the entry's id, date and document count. */
export interface UnreadItem {
  reason: string;
  address?: string;
  rule_id?: string;
  item_key?: string;
  seen_at?: string;
  entry_id?: string;
  /** "" when the entry's date could not be read. */
  created_at?: string;
  count?: number;
}

/** What a source's last complete full listing saw and did not read (`unread` of
 *  `knowledge.source.list` and `.inspect`), as the server answers a namespace admin: exact
 *  counts of the counted reasons, the reasons whose count could not be read, and on inspect
 *  the keep-out lines then a sample of the items. `private_only`: every item of the source
 *  is private, and only platform admins are shown its record. */
export interface KnowledgeSourceUnread {
  listing_id: string;
  at: string;
  counts: Record<string, number>;
  uncounted?: string[];
  truncated?: boolean;
  items?: UnreadItem[];
  private_only?: boolean;
}

/** Each reason the server records (`server.knowledge.domain.source_unread.REASONS`), in its
 *  order, in words; a test holds the keys equal to the server's. */
export const UNREAD_REASON_WORDS = {
  excluded: "excluded by a rule",
  not_member: "not a member",
  pending_notice: "waiting for confirmation",
  acl_stale: "stale access",
  ignored_label: "ignored label",
  creator_excluded: "creator excluded",
  shared_channel: "shared channel",
  over_cap: "over the source's limit",
  too_large: "too large",
  over_budget: "over budget",
} as const;

export const NOT_COUNTED_YET = "Not counted yet: no complete listing has finished since this server started counting";
export const UNREAD_FAILED = "The count could not be read; it is read again on the next refresh.";
export const ALL_READ = "Every item the last full listing saw was read";
export const PRIVATE_ONLY = "Shown to platform admins only: every item of this source is private";
/** The note an answer's `degraded` carries when the summary could not be read. */
export const UNREAD_FAILED_NOTE = "unread_failed";

/** A reason in words; an id the dashboard does not know shows as itself. */
export function reasonWords(reason: string): string {
  return (UNREAD_REASON_WORDS as Record<string, string>)[reason] ?? reason;
}

/** One reason's line: its id, its words and its count; null when the count could not be read. */
export interface UnreadLine {
  reason: string;
  words: string;
  count: number | null;
}

/** The counted reasons as the server sent them, then each uncounted one with no count: no
 *  line adds anything the answer did not send. */
export function unreadLines(unread: KnowledgeSourceUnread): UnreadLine[] {
  const counted = Object.entries(unread.counts ?? {}).map(([reason, count]) => ({
    reason,
    words: reasonWords(reason),
    count,
  }));
  const unknown = (unread.uncounted ?? []).map((reason) => ({ reason, words: reasonWords(reason), count: null }));
  return [...counted, ...unknown];
}

/** Whether the summary says the listing read every item it saw: never one only platform
 *  admins are shown. */
export function allRead(unread: KnowledgeSourceUnread): boolean {
  return !unread.private_only && unreadLines(unread).every((line) => line.count === 0) && !(unread.items ?? []).length;
}

/** A keep-out line in words: never a title or an address. */
export function keptOutLine(item: UnreadItem): string {
  const n = item.count ?? 0;
  const date = item.created_at ? item.created_at.slice(0, 10) : "date unknown";
  return `Kept out by a person erasure: entry ${item.entry_id ?? ""}, ${date}, ${n} ${n === 1 ? "document" : "documents"}`;
}
