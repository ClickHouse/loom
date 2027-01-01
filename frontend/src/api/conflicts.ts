// The conflict rows and their keys, and the Review queue's counts, behind the `api.ts`
// barrel. The Review queue, the Memories page and the memory drawer call them; the decision
// on a conflict is in `api/review.ts`.
import { post } from "../api";
import type { ConflictRow, Identity, RequestOpts, ReviewCounts } from "../api";

/** The namespace's Review queue counts from one read: `total` conflicted rows,
 *  `open_conflicts` open conflicts and `proposals` pending (absent from a server that does
 *  not count them). `fresh` counts now instead of answering from the replica's minute-long
 *  cache (the Review queue after a decision). */
export function countReview(
  id: Pick<Identity, "org" | "namespace">,
  opts: RequestOpts & { fresh?: boolean } = {},
): Promise<ReviewCounts> {
  return post(
    "/v1/conflicts.list",
    { org: id.org, namespace: id.namespace, count_only: true, fresh: opts.fresh },
    opts.signal,
  );
}

/** Where the next page of `listConflicts` starts: below `before_version` or, with
 *  `row_cursor`, after the last row listed among the rows of that version, so rows that
 *  share a version are each listed once. */
export interface ConflictCursor {
  before_version: number | string;
  row_cursor?: string;
}

export interface ConflictPage {
  rows: ConflictRow[];
  next_before_version: number | null;
  next_version_cursor?: string | null;
  /** Absent from a server that pages by version alone. */
  next_row_cursor?: string | null;
}

/** The cursor of the page after `page`, null on the last page. */
export function nextConflictCursor(page: ConflictPage): ConflictCursor | null {
  const version = page.next_version_cursor ?? page.next_before_version;
  if (version === null || version === undefined) return null;
  return page.next_row_cursor
    ? { before_version: version, row_cursor: page.next_row_cursor }
    : { before_version: version };
}

export async function listConflicts(
  id: Pick<Identity, "org" | "namespace">,
  opts: { limit?: number; fresh?: boolean } & Partial<ConflictCursor> & RequestOpts = {},
): Promise<ConflictPage> {
  const body: Record<string, unknown> = {
    org: id.org,
    namespace: id.namespace,
    limit: opts.limit || 50,
  };
  if (opts.before_version) body["before_version"] = opts.before_version;
  if (opts.before_version && opts.row_cursor) body["row_cursor"] = opts.row_cursor;
  if (opts.fresh) body["fresh"] = true;
  return post("/v1/conflicts.list", body, opts.signal);
}

/** A namespace's conflicted keys. Different memories can share a key.
 *  Read the memory's own status for a specific record. */
export async function conflictKeys(id: Pick<Identity, "org" | "namespace">, opts: RequestOpts = {}): Promise<string[]> {
  const r = await post<{ keys?: string[] | null }>(
    "/v1/conflicts.list",
    { org: id.org, namespace: id.namespace, keys_only: true },
    opts.signal,
  );
  return r.keys ?? [];
}
