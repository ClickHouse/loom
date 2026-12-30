// A person's review of a decision (decision.review): confirm it as written, edit and
// confirm it, mark it wrong, withdraw their own confirmation or mark, or accept or decline a
// proposed revision. Mirrors DecisionReviewInput and DecisionReviewOutput in
// server/memory/api/models_decision.py; imported by path, so it rides in the memory drawer's
// chunk alone.
import { post, type DecisionConfirmation, type DecisionPeople } from "../api";

/** What a person does to a decision with decision.review. */
export type ReviewAction = "confirm" | "correct" | "reject" | "withdraw" | "accept" | "decline";

/** The fields a correction changes: only those sent change, and '' clears a people field. */
export interface CorrectedFields {
  outcome?: string;
  reasoning?: string;
  alternatives?: string[];
  owner?: string;
  /** `YYYY-MM-DD`, or '' to clear. */
  due?: string;
  decision_maker?: string;
}

/** The people fields a review stored, and which of them name no person: neither an email a
 *  Loom account holds verified nor a person address the caller reads named them
 *  (`DecisionPeopleAnswer`). */
export interface ReviewedPeople extends DecisionPeople {
  unlinked?: ("decision_maker" | "owner")[];
}

export interface ReviewResult {
  ignored_args?: string[];
  /** False for a repeat, which wrote no record. */
  changed: boolean;
  memory_id: string;
  namespace: string;
  version: number;
  content_sha256: string;
  status: string;
  confirmation: DecisionConfirmation;
  review_id: string;
  /** Who the record names: `human:<subject>`, or `process:<subject>` for a service account. */
  actor?: string;
  check_flags_reviewed: number;
  sha256_before: string;
  participant: boolean;
  /** True when this withdraw reopened a decision marked wrong. */
  reopened?: boolean;
  /** True when a namespace admin's withdraw undid another person's mark. */
  as_admin?: boolean;
  /** After a confirm, a correction or an accept: the people fields as the decision's record
   *  stores them. */
  stored_people?: ReviewedPeople | null;
  degraded?: string[];
  /** True for a correction's dry run (`previewCorrection`), which stored nothing. */
  dry_run?: boolean;
}

/** The row and its assignment can change independently. Both use decimal strings. */
export interface EditVersions {
  ifVersion: string;
  ifRecordVersion: string;
}

/** Review the decision `memoryId`: confirm it as written, correct it (`fields`, then
 *  confirmed), mark it wrong (`reason`) or accept a proposed revision (`proposedRevisionId`),
 *  at the content hash `ifMatch` the caller read; withdraw the caller's own confirmation or
 *  mark (a namespace admin's withdraw also reopens another person's); or decline a proposed
 *  revision. A different statement hash, row version or record version returns 409.
 *  `dryRun`, for a
 *  correction alone, stores nothing (`previewCorrection`); `signal` aborts the request. */
export async function reviewDecision(
  id: { org: string; namespace: string },
  memoryId: string,
  action: ReviewAction,
  opts: {
    ifMatch?: string;
    ifVersion?: string;
    ifRecordVersion?: string;
    note?: string;
    fields?: CorrectedFields;
    reason?: string;
    proposedRevisionId?: string;
    dryRun?: boolean;
    signal?: AbortSignal;
  } = {},
): Promise<ReviewResult> {
  const body = {
    org: id.org,
    namespace: id.namespace,
    memory_id: memoryId,
    action,
    ...(opts.ifMatch ? { if_match_sha256: opts.ifMatch } : {}),
    ...(opts.ifVersion !== undefined ? { if_version: opts.ifVersion } : {}),
    ...(opts.ifRecordVersion !== undefined ? { if_record_version: opts.ifRecordVersion } : {}),
    ...(opts.fields ? { fields: opts.fields } : {}),
    ...(opts.reason ? { reason: opts.reason } : {}),
    ...(opts.note ? { note: opts.note } : {}),
    ...(opts.proposedRevisionId ? { proposed_revision_id: opts.proposedRevisionId } : {}),
    ...(opts.dryRun ? { dry_run: true } : {}),
  };
  return post<ReviewResult>("/v1/decision.review", body, opts.signal);
}

/** A correction's dry run, at the content hash `ifMatch` the caller read: checks the review,
 *  whether the correction's text may be stored for the decision's readers and what it changes,
 *  and stores and records nothing. The blacklist and the new version's other checks run on the
 *  save alone; a server a release behind refuses `dry_run` itself and changes nothing. */
export function previewCorrection(
  id: { org: string; namespace: string },
  memoryId: string,
  ifMatch: string,
  versions: EditVersions,
  fields: CorrectedFields,
  signal?: AbortSignal,
): Promise<ReviewResult> {
  return reviewDecision(id, memoryId, "correct", { ifMatch, ...versions, fields, dryRun: true, signal });
}
