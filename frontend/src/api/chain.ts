// The `memory.chain` client: the typed path behind a memory (why) or in front of it
// (impact). The types mirror `server/memory/api/models_chain.py`. Imported by path: the
// drawer's Why panel reads it, and `readDecision` reads a decision's record as its seed.
import { post } from "../api";
import type { RequestOpts } from "../api";
import type { DecisionRow } from "./decisions";
import type { KindAssessment, KindState } from "./kinds";

type Scope = { org: string; namespace: string };

export type ChainDirection = "why" | "impact" | "both";

/** One live row of a node that the caller reads. */
export interface ChainRow {
  memory_id: string;
  agent: string;
  user_id: string;
  session_id: string;
  memory_type: string;
  kind_state?: KindState;
  /** The served label (refuted, set aside, undecided); "" for none. */
  label: string;
  /** The first 200 characters of its text; "" when the row reads high. */
  excerpt: string;
  written_by: string;
  written_at: string | null;
  state_by: string;
  state_at: string | null;
  /** A hypothesis's assessments, newest first; [] for other rows. */
  assessments: KindAssessment[];
}

export interface ChainNode {
  memory_key: string;
  /** Edges from the seed; 0 for the seed. A decision's current version sits one hop past
   *  the decision with no edge between them, and each older version one hop past the
   *  version that replaces it. */
  hop: number;
  direction: "seed" | "why" | "impact";
  /** The node's live rows the caller reads, at most 5, newest first; for a version of a
   *  decision, the decision's row with that version's outcome as its text. */
  rows: ChainRow[];
  /** The namespace of a decision of another scope; absent for one of the request's. */
  namespace?: string;
  /** The record id of one version of a decision; absent for any other node. */
  version_id?: string;
}

export interface ChainEdge {
  from_key: string;
  to_key: string;
  relation: string;
  /** Each end's namespace and version record id, as its node names them; absent when empty. */
  from_namespace?: string;
  to_namespace?: string;
  from_version?: string;
  to_version?: string;
  author: string;
  /** When the edge was declared, else written. */
  at: string;
  /** The edge as one sentence, each end with its kind and status. */
  sentence: string;
}

/** A pending link or kind suggestion about a shown node; never part of the path. */
export interface ChainSuggestion {
  suggestion_id: string;
  what: "link" | "kind";
  from_key: string;
  to_key: string;
  relation: string;
  suggested_kind: string;
  said_by: string;
  /** The suggestion as one sentence, marked as not accepted. */
  sentence: string;
}

export interface MemoryChain {
  seed: string;
  seed_decision: DecisionRow | null;
  /** Every node shown, the seed first, then by hop, key, namespace and version. */
  nodes: ChainNode[];
  /** The edges whose two ends are both shown, newest first. */
  edges: ChainEdge[];
  suggested: ChainSuggestion[];
  /** Keys reached that the caller cannot read, or that hold no live row; never named. */
  not_shown: number;
  /** The walk stopped at 200 nodes a direction, or the decision leg at what the walks left
   *  of them a side, or a hop held more edges, or a node more decision links, than one read
   *  takes. */
  cut: boolean;
}

/** POST /v1/memory.chain (viewer): the rows `memoryKey` rests on and the evidence about it
 *  (`why`, the server's default), or the rows resting on it (`impact`), `depth` edges out
 *  (1 to 4, the server's default 3). An unreadable key answers 404 as a missing one. */
export async function readChain(
  scope: Scope,
  memoryKey: string,
  opts: { direction?: ChainDirection; depth?: number } & RequestOpts = {},
): Promise<MemoryChain> {
  const { direction, depth, signal } = opts;
  return post<MemoryChain>(
    "/v1/memory.chain",
    {
      org: scope.org,
      namespace: scope.namespace,
      memory_key: memoryKey,
      ...(direction ? { direction } : {}),
      ...(depth ? { depth } : {}),
    },
    signal,
  );
}
