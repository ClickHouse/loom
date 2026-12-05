// The `curator.status` client, imported from here rather than through the `api.ts` barrel:
// only the Review queue's Curator tab calls it.
import { post } from "../api";
import type { Identity, RequestOpts } from "../api";

/** The proposal queue in counts. */
export interface CuratorProposals {
  pending: number;
  /** Days the oldest pending proposal has waited; 0 when none is pending. */
  oldest_days: number;
  filed_7d: number;
  decided_7d: number;
  /** Why the section was not computed, or "". */
  unavailable?: string;
}

/** The tokens the guide and the pinned facts spend of their startup budgets. */
export interface CuratorPrimer {
  guide_tokens: number;
  guide_budget_tokens: number;
  pinned: number;
  pinned_tokens: number;
  pinned_budget_tokens: number;
  over: boolean;
  /** Why the pinned facts were not measured, or "". */
  unavailable?: string;
}

/** One fact a section lists. `title` is the server's words for `code`. */
export interface CuratorFinding {
  memory_id: string;
  memory_key: string;
  code: string;
  title: string;
  /** What the code counts for the fact; 0 for a code that counts nothing. */
  count: number;
  /** What the finding points at: a stale link's file and definition, or "". */
  ref?: string;
}

export interface CuratorFindings {
  items: CuratorFinding[];
  /** Why the section lists nothing, or "". */
  unavailable?: string;
}

/** The namespace's newest scheduled pass, from its row of the run ledger. */
export interface CuratorLastPass {
  run_id: string;
  started_at: string;
  /** The row's status: `active` while the pass runs, then `completed` or `failed`. */
  status: string;
  /** How the pass ended, as a code; "" while it runs. */
  outcome: string;
  duration_ms: number;
  mode: string;
  counts: Record<string, number>;
}

/** Every section is optional: a server on an earlier build answers the ones it has. So is
 *  the state of the scheduled pass, which such a server does not send. */
export interface CuratorStatus {
  /** The curator mode the namespace's registry row holds. */
  mode?: string;
  /** Whether the scheduled pass runs in the namespace: `off`, `deployment_off`, `waiting`,
   *  `overdue`, `failed` or `ok`. */
  state?: string | null;
  /** When the next pass is due; null where none will run. */
  next_due_at?: string | null;
  last_pass?: CuratorLastPass | null;
  proposals?: CuratorProposals | null;
  flagged?: CuratorFindings | null;
  stale?: CuratorFindings | null;
  primer?: CuratorPrimer | null;
  pin?: CuratorFindings | null;
  unpin?: CuratorFindings | null;
}

/** POST /v1/curator.status (admin): what in the namespace needs a person, every section.
 *  `limit` is the most findings a section lists; the answer carries no total. */
export async function curatorStatus(
  id: Pick<Identity, "org" | "namespace">,
  opts: { limit: number } & RequestOpts,
): Promise<CuratorStatus> {
  const body = { org: id.org, namespace: id.namespace, limit: opts.limit };
  return post<CuratorStatus>("/v1/curator.status", body, opts.signal);
}
