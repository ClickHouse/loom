// The stewardship clients, imported from here rather than through the `api.ts` barrel: only
// the Review queue's Stewardship tab and the item dialog call them.
import { post } from "../api";
import type { Identity, RequestOpts } from "../api";

/** What an assignment addresses: a shared memory by its key and agent, or the namespace,
 *  whose steward is the fallback for items with nobody to act. */
export type StewardTarget = { kind: "memory"; key: string; agent: string } | { kind: "namespace" };

/** One target as the server reads it now. `state` and `problem` are derived on every read. */
export interface StewardshipItem {
  target_kind: "memory" | "namespace";
  target_key: string;
  agent?: string;
  /** An account's subject or `group:<id>`; "" when nobody is named. */
  steward?: string;
  /** The account that should act: the steward, else the fallback steward, else "". */
  responsible?: string;
  /** Days between reviews; 0 for the namespace and for an item not under stewardship. */
  review_every_days?: number;
  /** `<erased>` after its user was erased. */
  assigned_by?: string;
  assigned_at?: string | null;
  state?: string | null;
  problem?: string | null;
}

/** Counts over every item of the namespace, whatever the request's filters. */
export interface StewardshipCounts {
  total?: number;
  by_state?: Record<string, number>;
  by_problem?: Record<string, number>;
}

export interface StewardshipList {
  items?: StewardshipItem[];
  /** The filters matched more items than were asked for. */
  truncated?: boolean;
  counts?: StewardshipCounts;
  fallback_steward?: string;
  fallback_problem?: string | null;
}

export interface StewardshipRead {
  /** False for a target that was never assigned. */
  found: boolean;
  item?: StewardshipItem | null;
}

type Scope = Pick<Identity, "org" | "namespace">;

function address(id: Scope, target: StewardTarget) {
  const scope = { org: id.org, namespace: id.namespace };
  return target.kind === "namespace"
    ? { ...scope, target_kind: "namespace" }
    : { ...scope, target_kind: "memory", target_key: target.key, agent: target.agent };
}

/** The item fields the register draws; the target is always returned. */
const LISTED_FIELDS = ["steward", "responsible", "review_every_days", "state", "problem"];

/** POST /v1/stewardship.list (viewer): the namespace's items under stewardship, those with a
 *  problem first. The filters run on the server; the counts cover every item. */
export async function listStewardship(
  id: Scope,
  opts: { mine: boolean; problemsOnly: boolean; limit: number } & RequestOpts,
): Promise<StewardshipList> {
  const body = {
    org: id.org,
    namespace: id.namespace,
    limit: opts.limit,
    mine: opts.mine,
    problems_only: opts.problemsOnly,
    fields: LISTED_FIELDS,
  };
  return post<StewardshipList>("/v1/stewardship.list", body, opts.signal);
}

/** POST /v1/stewardship.get (viewer): one target's assignment and state. */
export async function getStewardship(
  id: Scope,
  target: StewardTarget,
  opts: RequestOpts = {},
): Promise<StewardshipRead> {
  return post<StewardshipRead>("/v1/stewardship.get", address(id, target), opts.signal);
}

/** POST /v1/stewardship.assign (admin): name the steward, the interval, or both. A field
 *  left out keeps its stored value; an interval of 0 ends stewardship of the item. */
export async function assignStewardship(
  id: Scope,
  target: StewardTarget,
  change: { steward?: string; review_every_days?: number },
): Promise<{ changed: boolean; item?: StewardshipItem | null }> {
  return post("/v1/stewardship.assign", { ...address(id, target), ...change });
}
