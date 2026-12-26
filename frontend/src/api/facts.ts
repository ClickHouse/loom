// The API client is split by plane behind the `api.ts` barrel, so a view's client rides
// in that view's chunk and the shell evaluates only the functions it calls. Importers
// still import from `api.ts`.
import { post } from "../api";
import type { Coverage, RequestOpts } from "../api";
import { notApplied, requireApplied } from "../lib/notApplied";

// The entity-type filters of the facts reads, each worded as the line an older server's
// answer shows in place of the walk or the list, which it would have answered unfiltered.
const TYPE_FIELDS = {
  node_types: "entity type",
  neighbor_type: "entity type",
  subject_type: "entity type",
  object_type: "entity type",
};

/** `answer` when the server applied every type filter `body` sent; else throws the
 *  NotAppliedError whose line the Explorer and the Inspector show. */
function typesApplied<T extends { ignored_args?: string[] | null }>(op: string, answer: T, body: object): T {
  const sent = Object.keys(TYPE_FIELDS).filter((field) => field in body);
  return requireApplied(op, answer, sent, { labels: TYPE_FIELDS });
}

// ---------------------------------------------------------------------------
// Entity graph (facts.traverse, facts.related, facts.path, facts.list) — the Graph explorer.
// ---------------------------------------------------------------------------

export interface TraversalNode {
  entity: string;
  hop: number;
  cumulative_weight: number;
  via_co_occur: number;
  // Typed walk only: the edge's relation under its registered name, and its direction
  // relative to the parent as that name reads it.
  via_relation: string;
  via_direction: string;
  // Some fact behind the edge is stored the other way, under `read_from`, the relation's
  // inverse; absent when false and from a server a release behind.
  via_inverse?: boolean;
  read_from?: string | null;
  community_id: number | null;
  // Typed walk only: "extracted" | "inferred" | "facet"; "" on co-occurrence.
  via_provenance?: string;
  // Validity window of the edge that reached this node; ISO text, "" when unbounded.
  valid_from?: string;
  valid_to?: string;
  // The stored chain to this node; it starts at the seed or another spelling of it.
  path: string[];
  // Reported but not expanded by the hub policy.
  hub?: boolean;
  // The node's co-occurrence degree as the hub policy read it; 0 when off.
  degree?: number;
  // A closure only: the facts from the seed to this node, in order, each served under the
  // relation asked; entity_a is the end nearer the seed, direction "out" when entity_a is
  // the subject as served.
  chain?: PathEdge[];
  // With node_types only: the node's accepted entity type.
  entity_type?: string;
}

/** One asked name the namespace's identity widened to more stored names, or hides
 *  (`server/memory/api/models_identity.py::IdentityEntry`). */
export interface IdentityEntry {
  asked: string;
  namespace?: string | null;
  display_name: string;
  /** At most 10: the asked name first, then the display name, then by graph degree. */
  members_used: string[];
  members_total: number;
  /** A person marked the asked name not an entity: the read matched nothing for it. */
  hidden?: boolean;
  /** The `same` that joined its cluster, or the `not_entity` that hides it; null when the
   *  join is automatic. */
  decision?: { decision_id: string; decision: "same" | "not_entity"; actor: string; decided_at: string } | null;
}

export interface TraverseResponse {
  seed: string;
  seed_community_id: number | null;
  nodes: TraversalNode[];
  // True when the server's node ceiling cut the walk short.
  truncated?: boolean;
  // Entities the hub policy held back from expanding.
  hubs?: string[];
  // Set when `as_of` was sent: the graph is today's, filtered by that date.
  coverage?: Coverage | null;
  // What the namespace's identity did to the seed: widened it to other stored names, or
  // hides it; absent when it did neither.
  identity?: IdentityEntry[];
  // The sent fields a server a release behind did not apply: `closure` here means it
  // answered a plain walk.
  ignored_args?: string[];
}

export async function traverseFacts(
  id: { org: string; namespace: string },
  seed: string,
  opts: {
    max_hops?: number;
    top_k_per_hop?: number;
    labeled?: boolean;
    as_of?: string;
    max_nodes?: number;
    relations?: string[];
    // Follow `relations[0]`, which the namespace marks transitive, from the seed: "out"
    // what it reaches, "in" what reaches it.
    closure?: "out" | "in";
    // Walk only through nodes of these entity types or their subtypes; the seed is exempt.
    node_types?: string[];
  } & RequestOpts = {},
): Promise<TraverseResponse> {
  const body = {
    org: id.org,
    namespace: id.namespace,
    seed_entity: seed,
    // Sent only when given: the server walks 2 hops, and a closure 4.
    ...(opts.max_hops !== undefined ? { max_hops: opts.max_hops } : {}),
    top_k_per_hop: opts.top_k_per_hop ?? 12,
    min_co_occur: 1,
    labeled: opts.labeled ?? false,
    max_nodes: opts.max_nodes ?? 200,
    ...(opts.relations && opts.relations.length ? { relations: opts.relations } : {}),
    ...(opts.as_of ? { as_of: opts.as_of } : {}),
    ...(opts.closure ? { closure: opts.closure } : {}),
    ...(opts.node_types && opts.node_types.length ? { node_types: opts.node_types } : {}),
  };
  return typesApplied("facts.traverse", await post<TraverseResponse>("/v1/facts.traverse", body, opts.signal), body);
}

/** The namespace's accepted relations marked transitive, the ones a closure follows
 *  (namespace.list_ontology). */
export async function transitiveRelations(
  id: { org: string; namespace: string },
  opts: RequestOpts = {},
): Promise<string[]> {
  const r = await post<{ entries: { name: string; transitive?: boolean }[] }>(
    "/v1/namespace.list_ontology",
    { org: id.org, namespace: id.namespace, kind: "relation_verb", status: "accepted" },
    opts.signal,
  );
  return r.entries.filter((e) => e.transitive).map((e) => e.name);
}

/** An accepted entity type and its parent type, "" for a top-level one. */
export interface EntityTypeOption {
  kind: "entity_type";
  name: string;
  parent_type: string;
}

export interface EntityTypes {
  /** The namespace's accepted entity types, by name. */
  types: EntityTypeOption[];
  /** About how many entities each type holds; null when not asked, when the server could not
   *  count them, or when it does not count them yet (`countsApplied` false). */
  counts: Record<string, number> | null;
  countsApplied: boolean;
}

/** The accepted entity types a type filter offers; with `counts`, about how many entities
 *  each holds (namespace.list_ontology with `counts`, a scan of the namespace's type rows,
 *  so only a caller that shows them asks). */
export async function entityTypes(
  id: { org: string; namespace: string },
  opts: { counts: boolean } & RequestOpts,
): Promise<EntityTypes> {
  const r = await post<{
    entries: { name: string; parent_type?: string | null }[];
    type_counts?: Record<string, number> | null;
    ignored_args?: string[];
  }>(
    "/v1/namespace.list_ontology",
    {
      org: id.org,
      namespace: id.namespace,
      kind: "entity_type",
      status: "accepted",
      ...(opts.counts ? { counts: true } : {}),
    },
    opts.signal,
  );
  return {
    types: r.entries.map((e) => ({ kind: "entity_type", name: e.name, parent_type: e.parent_type ?? "" })),
    counts: r.type_counts ?? null,
    countsApplied: notApplied(r, ["counts"]).length === 0,
  };
}

// One hop of co-occurrence neighbours (facts.related), for expanding a node
// in place: no path, no ring — the caller hangs each entity under the node it expanded.
export interface RelatedEntity {
  entity: string;
  co_occur: number;
  role: "subject" | "object" | "both";
  // With neighbor_type only: the neighbour's accepted entity type.
  entity_type?: string;
}

export interface RelatedResponse {
  entity: string;
  related: RelatedEntity[];
  ignored_args?: string[];
}

export async function relatedFacts(
  id: { org: string; namespace: string },
  entity: string,
  // `neighbor_type`: only the neighbours of that entity type or a subtype.
  opts: { top_k?: number; as_of?: string; neighbor_type?: string } & RequestOpts = {},
): Promise<RelatedResponse> {
  const body = {
    org: id.org,
    namespace: id.namespace,
    entity,
    top_k: opts.top_k ?? 12,
    ...(opts.as_of ? { as_of: opts.as_of } : {}),
    ...(opts.neighbor_type ? { neighbor_type: opts.neighbor_type } : {}),
  };
  return typesApplied("facts.related", await post<RelatedResponse>("/v1/facts.related", body, opts.signal), body);
}

// How two entities connect (facts.path): a bounded bidirectional search over
// the same validity-filtered edges the walk uses. `found=false` with
// `truncated=false` means not connected within `max_hops` on qualifying edges.
export interface PathEdge {
  entity_a: string;
  entity_b: string;
  relation: string;
  direction: string;
  co_occur: number;
  valid_from: string | null;
  valid_to: string | null;
  // As on TraversalNode.
  via_inverse?: boolean;
  read_from?: string | null;
}
export interface PathResponse {
  entity_a: string;
  entity_b: string;
  found: boolean;
  path: string[];
  edges: PathEdge[];
  hops: number;
  truncated: boolean;
  // Set when `as_of` was sent: the graph is today's, filtered by that date.
  coverage?: Coverage | null;
}

export async function pathFacts(
  id: { org: string; namespace: string },
  a: string,
  b: string,
  opts: {
    max_hops?: number;
    top_k_per_hop?: number;
    labeled?: boolean;
    as_of?: string;
    relations?: string[];
  } & RequestOpts = {},
): Promise<PathResponse> {
  return post<PathResponse>(
    "/v1/facts.path",
    {
      org: id.org,
      namespace: id.namespace,
      entity_a: a,
      entity_b: b,
      max_hops: opts.max_hops ?? 3,
      top_k_per_hop: opts.top_k_per_hop ?? 12,
      min_co_occur: 1,
      labeled: opts.labeled ?? false,
      ...(opts.relations && opts.relations.length ? { relations: opts.relations } : {}),
      ...(opts.as_of ? { as_of: opts.as_of } : {}),
    },
    opts.signal,
  );
}

// Typed triples about an entity (facts.list), with the rows behind each and
// the "stale" flag: a served triple with no live source row. A source's `status` is
// its row's, "deleted" for a deleted memory.
export interface FactSourceRef {
  memory_key: string;
  status: string;
}
export interface FactRow {
  subject: string;
  relation: string;
  object: string;
  co_occur: number;
  last_seen: string;
  provenance: string;
  source_keys: string[];
  sources: FactSourceRef[];
  stale: boolean;
  // The accepted entity type of each end, "" when it has none; absent from a server a
  // release behind.
  subject_type?: string;
  object_type?: string;
  // False when the identity joins this subject with another stored name that states a
  // newer value of this single-valued relation; absent from a server a release behind.
  current?: boolean;
  not_current_reason?: string | null;
  // `relation` is the registered name. Some fact behind the row is stored the other way,
  // under `read_from`, the relation's inverse; absent when false and from a server a
  // release behind. The API's `relation_stored` is not read: no view shows a stored verb.
  via_inverse?: boolean;
  read_from?: string | null;
}

export interface FactsPage {
  rows: FactRow[];
  truncated: boolean;
  ignored_args?: string[];
}

export async function listFacts(
  id: { org: string; namespace: string },
  // `entity` is subject OR object and wins over `subject`/`object`, which AND
  // together (the rows behind one edge). `provenance` keeps only those tiers;
  // `subject_type` and `object_type` only the rows whose served end has that entity type or
  // a subtype.
  opts: {
    entity?: string;
    subject?: string;
    object?: string;
    limit?: number;
    as_of?: string;
    provenance?: Array<"extracted" | "inferred" | "facet">;
    subject_type?: string;
    object_type?: string;
  } & RequestOpts = {},
): Promise<FactsPage> {
  const body = {
    org: id.org,
    namespace: id.namespace,
    ...(opts.entity ? { entity: opts.entity } : {}),
    ...(!opts.entity && opts.subject ? { subject: opts.subject } : {}),
    ...(!opts.entity && opts.object ? { object: opts.object } : {}),
    limit: opts.limit ?? 12,
    include_sources: true,
    include_source_status: true,
    ...(opts.provenance && opts.provenance.length ? { provenance: opts.provenance } : {}),
    ...(opts.as_of ? { as_of: opts.as_of } : {}),
    ...(opts.subject_type ? { subject_type: opts.subject_type } : {}),
    ...(opts.object_type ? { object_type: opts.object_type } : {}),
  };
  return typesApplied("facts.list", await post<FactsPage>("/v1/facts.list", body, opts.signal), body);
}
