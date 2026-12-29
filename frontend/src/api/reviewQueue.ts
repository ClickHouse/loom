// The Review queue's Decisions tab reads: the decisions that wait for a person, from every
// source the extractor mines (meetings, chats, email threads, issues and documents) and
// recorded decisions whose owner or decision maker no person confirmed, and those marked
// wrong, and the purge of a collection's decisions no one can read. Mirrors
// DecisionReviewQueueInput, DecisionReviewQueueOutput and DecisionPurgeOrphanedOutput in
// server/memory/api/models_decision.py; imported by path, so it rides in the Review queue's
// chunk.
import {
  post,
  type DecisionCheckFlag,
  type DecisionConfirmation,
  type DecisionOrigin,
  type DecisionPeople,
  type DecisionProposedRevision,
  type DecisionQuote,
} from "../api";
import type { MinedOrigin } from "../lib/decisionWords";
import type { LowConfidenceSpan } from "../lib/discussion";
import type { WorklistEntry } from "./assistant";
import { decisionCheckFailed } from "./reviewWork";

/** What a decision waits for, as the queue's `kind` filter names it: a pending proposed
 *  revision, a kept version re-derived from the collection's other sources when its
 *  source stopped being read by the whole collection, a mined decision no person
 *  confirmed, an owner or decision maker no person confirmed, an open decision whose
 *  owner left, or a private decision whose owner its item's list no longer admits (the
 *  last two listed only under that filter). */
export type ReviewKind =
  | "proposed_revision"
  | "returned"
  | "unconfirmed"
  | "people_lead"
  | "owner_inactive"
  | "owner_unadmitted";

/** Who had confirmed a version a narrowing re-derived: the actor, as the review history
 *  names it ("" when it was kept for another reason), and whether it was you. */
export interface ReturnedOut {
  confirmed_by: string;
  by_you: boolean;
}

/** The item a queued decision was mined from. Its title, topic and link are '' when the
 *  caller may not read the document's namespace. */
export interface QueueItem {
  title: string;
  topic: string;
  item_time: string | null;
  source_uri: string;
  source_name: string;
  link: string;
}

/** A queued decision's outcome quote: the served quote, its check-flag spans and
 *  low-confidence spans counted from its first character, and the turns before and after it
 *  ('' without a turn map, or in a namespace the caller may not read). */
export interface QueueQuote extends DecisionQuote {
  check_spans: [number, number][];
  low_confidence_spans: LowConfidenceSpan[];
  turn_before: string;
  turn_after: string;
}

/** One decision that waits for a person (or, in the Marked wrong view, whose mark stands). */
export interface QueueRow extends DecisionPeople {
  memory_id: string;
  namespace: string;
  memory_key: string;
  /** '' | low | medium | high. A `high` decision's hash, outcome and scenario are '', and
   *  each review naming the hash is refused (`sensitive`): its drawer serves them. */
  sensitivity: string;
  /** What decision.review's Confirm names; '' for a `high` decision. */
  content_sha256: string;
  version: number;
  outcome: string;
  category: string;
  scenario: string;
  origin: DecisionOrigin;
  confirmation: DecisionConfirmation;
  check_flags: DecisionCheckFlag[];
  item: QueueItem;
  quote: QueueQuote | null;
  /** The edge's other supporting quotes, at most 5. */
  more_quotes_count: number;
  /** Those quotes, served with `include_quotes`. */
  more_quotes: DecisionQuote[];
  review_actions: string[];
  review_refusals: Record<string, string>;
  review_refusal_text: Record<string, string>;
  caller_participant: boolean;
  caller_review: string;
  /** How to use the decision: follow it, validate it as a lead or recheck its source, with
   *  the reasons. Set on every row; absent from an earlier server. */
  use_guidance?: { next_step: string; reasons: string[]; review?: string };
  /** The first of `kinds`, which the row is shown as; absent from a server a release
   *  behind, whose rows are all unconfirmed. */
  kind?: string;
  /** Every kind the decision waits for, in a fixed order. */
  kinds?: string[];
  /** The pending proposed revision, while `kinds` holds `proposed_revision`. */
  proposed_revision?: DecisionProposedRevision | null;
  /** While `kinds` holds `returned`: who had confirmed the version re-derived. Absent from
   *  an older server. */
  returned?: ReturnedOut | null;
  /** `per_item` for a private decision, read under its item's list and served with its
   *  collection's namespace; '' or absent otherwise. */
  access?: "" | "per_item";
}

export interface ReviewQueuePage {
  rows: QueueRow[];
  /** About: rows the review records read confirmed are dropped from a page. */
  total: number;
  participant_items: number;
  /** On an empty first page with a window: how many wait outside it. */
  older_total: number;
  /** For an admin of the collection, on the default view's first page: its private
   *  decisions no person their item's list admits may review; 0 otherwise. */
  no_reviewer_count?: number;
  /** True when `no_reviewer_count` is a floor: more private decisions follow those read. */
  no_reviewer_capped?: boolean;
  next_cursor: string;
  degraded?: string[];
}

/** The filters of decision.review_queue; an unset one is not sent. */
export interface ReviewQueueFilters {
  origin?: MinedOrigin;
  kind?: ReviewKind;
  source?: string;
  hasCheckFlags?: boolean;
  needsEvidence?: boolean;
  participantMine?: boolean;
  /** 0 lists every date; the server's default is 30. */
  windowDays?: number;
  sourceUri?: string;
  memoryKey?: string;
  markedWrong?: boolean;
  includeQuotes?: boolean;
  limit?: number;
  cursor?: string;
}

/** The decisions of the namespace that wait for a person, newest said first; with
 *  `markedWrong`, the decisions whose mark stands, newest mark first. A cursor is replayed
 *  with the filters it was made with. */
export async function listReviewQueue(
  id: { org: string; namespace: string },
  f: ReviewQueueFilters,
  opts: { signal?: AbortSignal } = {},
): Promise<ReviewQueuePage> {
  const body: Record<string, unknown> = { org: id.org, namespace: id.namespace };
  const fields: [string, unknown][] = [
    ["origin", f.origin],
    ["kind", f.kind],
    ["source", f.source || undefined],
    ["has_check_flags", f.hasCheckFlags],
    ["needs_evidence", f.needsEvidence],
    ["participant_mine", f.participantMine || undefined],
    ["window_days", f.windowDays],
    ["source_uri", f.sourceUri || undefined],
    ["memory_key", f.memoryKey || undefined],
    ["marked_wrong", f.markedWrong || undefined],
    ["include_quotes", f.includeQuotes || undefined],
    ["limit", f.limit],
    ["cursor", f.cursor || undefined],
  ];
  for (const [name, value] of fields) if (value !== undefined) body[name] = value;
  return post<ReviewQueuePage>("/v1/decision.review_queue", body, opts.signal);
}

/** The worklist kinds whose entries the Decisions tab lists above its rows: one entry per
 *  person who left with open decisions they own, for an admin one for the collection when it
 *  holds decisions no one can read, and one for its private decisions whose owner can no
 *  longer read them. */
export const DECISION_ENTRY_KINDS = ["decision_owner_inactive", "decision_orphaned", "decision_owner_unadmitted"];
/** The entry of a collection whose per-item decisions no one can read: the item each came
 *  from is no longer listed. Its `open_count` counts them. */
export const ORPHANED_KIND = "decision_orphaned";
/** The entry of a collection's private decisions whose owner its item's list no longer
 *  admits. Its `open_count` counts them. */
export const UNADMITTED_KIND = "decision_owner_unadmitted";
/** The most entries of each such kind the tab lists; the rest are counted. */
export const DECISION_ENTRY_LIMIT = 20;

export interface DecisionEntries {
  entries: WorklistEntry[];
  /** The entries past `DECISION_ENTRY_LIMIT`: counted, not listed. */
  more: number;
  /** Some checks failed. Keep the entries from the checks that completed. */
  unavailable?: boolean;
}

/** The worklist's decision entries, from one namespace.worklist read; `fresh` reads them
 *  right after a review, whichever replica answers. A kind the caller's role may not list
 *  has none. */
export async function listDecisionEntries(
  id: { org: string; namespace: string },
  opts: { fresh?: boolean; signal?: AbortSignal } = {},
): Promise<DecisionEntries> {
  const r = await post<{
    kinds?: { kind: string; total: number }[];
    entries?: WorklistEntry[];
    not_listed?: { kind: string; cause: string }[];
    degraded?: string[];
  }>(
    "/v1/namespace.worklist",
    {
      org: id.org,
      namespace: id.namespace,
      kinds: DECISION_ENTRY_KINDS,
      limit: DECISION_ENTRY_LIMIT,
      ...(opts.fresh ? { fresh: true } : {}),
    },
    opts.signal,
  );
  const ours = (kind: string) => DECISION_ENTRY_KINDS.includes(kind);
  const entries = (r.entries ?? []).filter((e) => ours(e.kind));
  const total = (r.kinds ?? []).reduce((n, k) => n + (ours(k.kind) ? k.total : 0), 0);
  const unavailable =
    decisionCheckFailed(r.degraded) || r.not_listed?.some((k) => ours(k.kind) && k.cause === "unavailable");
  return { entries, more: Math.max(0, total - entries.length), unavailable };
}

/** decision.purge_orphaned's answer: the collection's decisions no one can read (`count`,
 *  the first `ORPHANS_MAX` by id when `capped`), the hash a purge of them takes and, on a
 *  purge, how many were handed to the background delete. */
export interface OrphanedPurge {
  count: number;
  capped: boolean;
  preview_sha256: string;
  queued: number;
}

/** Counts the collection's orphaned decisions (no `previewSha256`), or deletes the set a
 *  count hashed: a set that changed since is refused `preview_changed`, and a deployment
 *  that runs no decision cascade refuses both `cascade_off`. */
export async function purgeOrphanedDecisions(
  id: { org: string; namespace: string },
  previewSha256 = "",
): Promise<OrphanedPurge> {
  return post<OrphanedPurge>("/v1/decision.purge_orphaned", {
    org: id.org,
    namespace: id.namespace,
    ...(previewSha256 ? { preview_sha256: previewSha256 } : {}),
  });
}
