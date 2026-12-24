// One coding session's receipt: what it cost and which memories it was served
// (server/insights/api/models_session.py). Imported by path, so it loads with the session
// timeline and not at boot.
import { post } from "../api";
import type { RequestOpts } from "../api";

export interface CostLine {
  usd: number;
  input_tokens: number;
  output_tokens: number;
  embedding_tokens: number;
  /** Some of it is estimated: a share of a batch, or a call whose provider reported no usage. */
  estimated: boolean;
  unpriced_calls: number;
}
export interface SessionCost {
  /** null: the client reported no turns. */
  agent_model: CostLine | null;
  loom_requests: CostLine;
  loom_background: CostLine;
  /** null without `agent_model`. */
  total: CostLine | null;
  /** Why the numbers may leave something out: the keys of `PARTIAL_WORDS`. */
  partial: string[];
  shared_work_note: string;
}
export interface ServedMemory {
  namespace: string;
  memory_key: string;
  version: string;
  /** What happened to it since it was served: current, changed, deleted, "" when not known. */
  since: string;
  pinned: boolean;
  verified: boolean;
  /** What the session reported of it: at most one of the three. */
  used: boolean;
  likely_used: boolean;
  misled: boolean;
}
/** The memories one answer served. */
export interface MemoryRead {
  ts: string;
  request_id: string;
  /** What began it: a key of `TRIGGER_TEXT`. */
  trigger: string;
  /** The failed command's program and subcommand, or the file's path; else "". */
  cause: string;
  operation: string;
  items: ServedMemory[];
}
export interface ReceiptCoverage {
  receipts_on: boolean;
  /** Reads before this are no longer kept; null when the session began later. */
  kept_since: string | null;
  truncated: boolean;
  starts_before: boolean;
}
export interface SessionReceipt {
  session_id: string;
  client: string;
  first_ts: string | null;
  last_ts: string | null;
  /** The caller made some of its calls, which does not make it the caller's session. */
  own: boolean;
  /** The client has not closed the session yet. */
  running: boolean;
  /** "no_such_session" when the caller sees nothing of it, else "". */
  empty_reason: string;
  /** null: could not be read, or nothing is visible. So are `reads` and `totals`. */
  cost: SessionCost | null;
  reads: MemoryRead[] | null;
  totals: { reads: number; memories: number } | null;
  silent: { total: number; by_reason: Record<string, number> };
  silent_known: boolean;
  coverage: ReceiptCoverage | null;
  next_cursor: string;
}

/** Reads per page, the most the op takes, and the pages that hold the 5,000 memories it reads. */
const PAGE = 1000;
const PAGES = 5;

/** POST /v1/session.receipt: the whole receipt, every page of its reads joined. A page that
 *  fails fails the call, and one that could not read the memories leaves `reads` and `totals`
 *  null. */
export async function sessionReceipt(
  q: { org: string; session_id: string; since_hours: number },
  opts: RequestOpts = {},
): Promise<SessionReceipt> {
  const read = (cursor: string) =>
    post<SessionReceipt>("/v1/session.receipt", { ...q, limit: PAGE, cursor }, opts.signal);
  const receipt = await read("");
  let { reads, next_cursor: next } = receipt;
  for (let page = 1; next && page < PAGES; page++) {
    const more = await read(next);
    reads = reads && more.reads && [...reads, ...more.reads];
    next = more.next_cursor;
  }
  return { ...receipt, reads, totals: reads && receipt.totals, next_cursor: next };
}
