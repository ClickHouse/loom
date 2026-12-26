// The words of the Audit log: the Events tab's filters, counts and notices, then the Reads tab's.

/** The periods the list reads, newest events first; the first is the default. The value is
 *  the number of days, as the address holds it. */
export const AUDIT_PERIODS: { value: string; label: string }[] = [
  { value: "7", label: "7 days" },
  { value: "30", label: "30 days" },
  { value: "90", label: "90 days" },
];
export type AuditPeriodDays = 7 | 30 | 90;

/** The label of a period, as a sentence names it ("the last 30 days"). */
export function periodLabel(days: AuditPeriodDays): string {
  return AUDIT_PERIODS.find((p) => p.value === String(days))?.label ?? AUDIT_PERIODS[0].label;
}

export const PERIOD_GROUP = "Time window";

export const ONLY_THIS_ACTOR = "Only this actor";
export const ONLY_THIS_EVENT_TYPE = "Only this event type";

export const actorChip = (actor: string) => `Actor: ${actor}`;
export const removeActorChip = (actor: string) => `Remove filter: actor ${actor}`;
/** `label` is the event type's plain label, never the type itself. */
export const eventChip = (label: string) => `Event: ${label}`;
export const removeEventChip = (label: string) => `Remove filter: event ${label}`;

/** The text box filters the rows the page holds and asks the server nothing. */
export const FILTER_PLACEHOLDER = "Filter the loaded events";

/** The toolbar's count while the text box holds text. */
export const matchCount = (shown: number, loaded: number) => `${shown} of ${loaded} loaded events match`;

const newest = (loaded: number) => `Showing the newest ${loaded === 1 ? "1 event" : `${loaded} events`}`;
/** Beside "Load more": how far the loaded rows reach. */
export const newestOf = (loaded: number, period: string) =>
  `${newest(loaded)} of the last ${period}. Load more to look further back.`;

export const noEventsIn = (period: string) => `No audit events in the last ${period}.`;
/** In place of `noEventsIn` over a page with no row while older pages remain. */
export const noEventsLoadedIn = (period: string) =>
  `No audit events loaded yet from the last ${period}. Load more to look further back.`;

export const ACTOR_FILTER_IGNORED =
  "This server is a release behind and ignored the actor filter. The list shows every actor.";

// A team vocabulary term's history (`?term=<kind>/<name>`), read whole with no period.
/** `term` reads "customer (entity type)". */
export const termChip = (term: string) => `Term: ${term}`;
export const removeTermChip = (name: string) => `Remove filter: term ${name}`;
/** Beside the time window, which a term's read does not use. */
export const TERM_HISTORY_IN_FULL = "A term's history is listed in full.";
/** Beside "Load more" under a term, in place of `newestOf`. */
export const newestOfTerm = (loaded: number, name: string) =>
  `${newest(loaded)} of ${name}. Load more to look further back.`;
/** In its place when the server ignored the term: the rows are every event, with no period. */
export const newestOfAll = (loaded: number) => `${newest(loaded)}. Load more to look further back.`;
export const noEventsFor = (name: string) => `No audit events for ${name}.`;
/** In place of `noEventsFor` over a page with no row while older pages remain. */
export const noEventsLoadedFor = (name: string) =>
  `No audit events loaded yet for ${name}. Load more to look further back.`;
/** In their place when the server ignored the term. */
export const NO_EVENTS_LOADED = "No audit events loaded yet. Load more to look further back.";
/** Under `noEventsFor`, from the term's registry entry: "Updated 2d ago by ann." */
export const TERM_UPDATED = "Updated";
export const termUpdatedBy = (who: string) => ` by ${who}.`;
export const TERM_FILTER_IGNORED =
  "This server is a release behind and ignored the term filter. The list shows every event, not only this term's.";

// The notice while the server counts audit rows it could not write. It says "may": the
// count names no organization and no namespace, so this list may not be the one missing a row.
export const LOG_MAY_BE_INCOMPLETE = "This log may be incomplete.";
export const EVENTS_NOT_WRITTEN = " Some audit events could not be written, so they may be missing from this list.";
/** Drawn only while the problem notice on the page lists that problem. */
export const SEE_PROBLEM_NOTICE = " The problem notice on this page says what to do.";

export const REQUEST = "Request";
export const COPY = "Copy";
export const COPY_REQUEST_ID = "Copy the request id";
export const NAMESPACE = "Namespace";

// ===== Reads: the read receipts of the namespaces the reader administers =====

export const READS_TABLE = "Read receipts";
export const READS_FILTERS = "Filter read receipts";
export const READS_PAGES = "Read receipt pages";
export const NAMESPACE_FILTER = "Namespace";
export const EVERY_NAMESPACE = "Every namespace I administer";
export const READER = "Reader (exact principal)";
export const PERSON = "Person (as reader, person read for or audience)";
export const BOT = "Bot";
export const SOURCE = "Source";
export const ITEM_KIND = "Item kind";
export const ANY_KIND = "Any kind";
export const ITEM_KEY = "Item key";
/** Under the Item key field while a kind is picked and no key is typed. */
export const ITEM_KEY_NEEDED = "Type the item's key to filter by one item, or pick Any kind.";
export const REQUEST_ID = "Request id";
export const RUN_ID = "Run id";
export const RUN_FILTER_IGNORED =
  "This server is a release behind and ignored the run filter. The list shows the reads of every run.";
export const APPLY_FILTERS = "Apply filters";
export const CLEAR_FILTERS = "Clear filters";
export const OPEN_REQUEST = "Open request";
export const PREVIOUS = "Previous";
export const NEXT = "Next";

/** The kinds of item a receipt names, as the Item kind select offers them. */
export const RECEIPT_KINDS: { value: string; label: string }[] = [
  { value: "memory", label: "Memory" },
  { value: "document", label: "Document" },
  { value: "skill", label: "Skill" },
  { value: "list_entry", label: "Listed item" },
  { value: "source_copy", label: "Source copy" },
  { value: "live_op", label: "Live call" },
  { value: "live_item", label: "Live result" },
  { value: "code_catch_up", label: "Catch-up position" },
];

/** A receipt kind's label; a kind this page does not know reads as it is stored. */
export const receiptKind = (kind: string) => RECEIPT_KINDS.find((k) => k.value === kind)?.label ?? kind;

/** The table's columns, in order. */
export const RECEIPT_COLUMNS = {
  when: "When",
  namespace: "Namespace",
  operation: "Operation",
  item: "Item",
  source: "Source",
  leg: "Leg",
  credential: "Credential",
  bot: "Bot",
  reader: "Reader",
  person: "Person read for",
  audience: "Audience",
  request: "Request",
} as const;

export const LOADING_READS = "Loading reads…";
export const NO_READS = "No reads in this window";
export const NO_READS_DETAIL =
  "A receipt is written for each item a read returns in a namespace you administer, and lists here once someone reads.";
export const PAGE_EXPIRED = "This page expired. Start again from the first page.";
export const FIRST_PAGE = "Start again";
export const NO_ADMIN = "You administer no namespace in this organization, so it has no reads to show you.";
/** A query that named a namespace the caller reads but does not administer. */
export const NOT_NAMESPACE_ADMIN = "You do not administer this namespace, so it has no reads to show you.";

/** The request drawer's heading: the drawer sends no filter but the window. */
export const REQUEST_RECEIPTS = "Every receipt of this request you can see";

/** The rows a page shows, counted from the query's first receipt; no total, which would read
 *  every receipt of the window. */
export const receiptRange = (from: number, to: number) => `Receipts ${from}–${to}`;
export const AND_MORE = "and more";

/** The window's start, moved up to the oldest receipt kept. */
export const keptFrom = (days: number, date: string) => `Receipts are kept for ${days} days; showing from ${date}`;
