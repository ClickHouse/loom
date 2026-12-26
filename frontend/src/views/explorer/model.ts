import type {
  FactRow,
  PathEdge,
  PathResponse,
  RelatedEntity,
  TaxonomyEntry,
  TraverseResponse,
  TraversalNode,
} from "../../api";

/**
 * The Explorer's walk model: one normalised tree, seed first, that a `facts.traverse`
 * result seeds and `facts.related` extends in place. Every node hangs off exactly one
 * parent (the node before it on its path), is reported once (a global visited set), and
 * the whole tree never holds more than `NODE_CAP` entities — an expand that would cross
 * the cap keeps the strongest new children and says so, the way the server does for a
 * walk.
 *
 * Facets (relation / provenance chips), collapse and pin are view state
 * applied over the model by `visibleNodes`, never written into it: a
 * facet change filters what is drawn, a pinned node survives the filter
 * with its ancestors, a collapsed node hides its descendants and shows
 * their count. Changing any of them never touches the selection.
 */

export const NODE_CAP = 200;

export type Provenance = "extracted" | "inferred" | "facet";
export const PROVENANCE_TIERS: Provenance[] = ["extracted", "inferred", "facet"];
export function isProvenance(s: string): s is Provenance {
  return s === "extracted" || s === "inferred" || s === "facet";
}

export interface XNode {
  entity: string;
  hop: number;
  via_co_occur: number;
  /** The edge's relation under its registered name; `via_direction` is the one it reads,
   *  so an edge read from the relation's inverse is drawn once, in that direction. */
  via_relation: string;
  via_direction: string;
  /** Some fact behind the edge is stored the other way, under `read_from`. */
  via_inverse?: boolean;
  read_from?: string | null;
  via_provenance: string;
  valid_from: string;
  valid_to: string;
  community_id: number | null;
  /** The chain to this node: the stored name of the seed its first edge is on, then each node by its `entity`. */
  path: string[];
  /** The node before it on the path; null for the seed only. */
  parent: string | null;
  /** How the node entered the tree: the walk, or an expand in place. */
  origin: "walk" | "expand";
  /** Reported but not expanded by the hub policy. */
  hub?: boolean;
  /** A closure only: the facts from the seed to this node, in order, as the closure serves them. */
  chain?: PathEdge[];
  /** Under a Type pick only: the node's accepted entity type, which its label shows. */
  entity_type?: string;
}

export interface WalkModel {
  seed: string;
  seedCommunityId: number | null;
  /** Insertion order = hop order for the walk, then expands appended. */
  nodes: Map<string, XNode>;
  /** The server trimmed the walk or an expand hit the cap. */
  truncated: boolean;
  /** A closure: the relation followed, as the namespace names it, and the direction. */
  closure?: { relation: string; direction: "out" | "in" };
}

export type Selection = { kind: "node"; entity: string } | { kind: "edge"; parent: string; child: string } | null;

export interface EdgeFilters {
  /** Empty = every relation. */
  relations: Set<string>;
  /** Empty = every tier. */
  provenance: Set<Provenance>;
}

export function emptyFilters(): EdgeFilters {
  return { relations: new Set(), provenance: new Set() };
}

export function hasEdgeFilters(f: EdgeFilters): boolean {
  return f.relations.size > 0 || f.provenance.size > 0;
}

// A first-hop node hangs off the root whichever spelling of the seed its edge is stored
// on: `path[0]` names that spelling, which is not the node's place in the tree.
function parentFromPath(n: TraversalNode, seed: string): string {
  const p = n.path || [];
  return p.length > 2 ? p[p.length - 2] : seed;
}

/** The node the edge to `n` leaves from: its parent node's name, or for a first-hop node
 *  the stored name of the seed its edge is on. Shown wherever an edge is named. */
export function edgeSource(n: Pick<XNode, "path" | "parent">): string | null {
  return n.path.at(-2) ?? n.parent;
}

/** The inverse an edge's facts are read from, on an edge that has one; nothing else, so a
 *  node from a server a release behind, which sends neither field, carries no marker. */
function readFrom(e: { via_inverse?: boolean; read_from?: string | null }): Pick<XNode, "via_inverse" | "read_from"> {
  return e.via_inverse ? { via_inverse: true, read_from: e.read_from ?? null } : {};
}

// The most `source_keys` and `sources` `facts.list` serves on a row, a merged one too.
const SOURCE_KEYS = 10;

// A tier's rank, strongest first as the chips list them; a tier this build does not know
// ranks with "inferred", as the server's merge ranks it.
function tierRank(tier: string): number {
  return isProvenance(tier) ? PROVENANCE_TIERS.indexOf(tier) : 1;
}

/** Rows of one fact the reads of a pair served apart, as one: the two reads of an edge's
 *  ends each find the facts stored with that end first, so a fact stored both ways, or
 *  read the other way from its inverse, comes once from each. Keyed by the displayed
 *  subject, relation and object, in the order first read, and merged as `facts.list`
 *  merges a fact's rows: co-mentions summed, the latest sighting and the strongest tier,
 *  each end's type, the source keys and sources of both up to `SOURCE_KEYS`, stale only
 *  when both are and current only when both are, and the inverse a row is read from when
 *  either is. */
export function mergeFacts(rows: readonly FactRow[]): FactRow[] {
  const out = new Map<string, FactRow>();
  for (const row of rows) {
    const key = `${row.subject}|${row.relation}|${row.object}`;
    const held = out.get(key);
    if (!held) {
      out.set(key, row);
      continue;
    }
    const sources = new Map(held.sources.map((s) => [s.memory_key, s]));
    for (const s of row.sources) if (!sources.has(s.memory_key)) sources.set(s.memory_key, s);
    const inverse = held.via_inverse || row.via_inverse;
    const current = held.current !== false && row.current !== false;
    out.set(key, {
      ...held,
      co_occur: held.co_occur + row.co_occur,
      last_seen: held.last_seen >= row.last_seen ? held.last_seen : row.last_seen,
      provenance: tierRank(row.provenance) < tierRank(held.provenance) ? row.provenance : held.provenance,
      subject_type: held.subject_type || row.subject_type,
      object_type: held.object_type || row.object_type,
      source_keys: [...new Set([...held.source_keys, ...row.source_keys])].slice(0, SOURCE_KEYS),
      sources: [...sources.values()].slice(0, SOURCE_KEYS),
      stale: held.stale && row.stale,
      ...(current ? {} : { current: false, not_current_reason: held.not_current_reason || row.not_current_reason }),
      ...(inverse ? { via_inverse: true, read_from: held.read_from || row.read_from || null } : {}),
    });
  }
  return [...out.values()];
}

/** A `facts.traverse` result as a model. The seed is the tree's root and is
 *  not in `nodes` (the server does not echo it as a hop-0 row). */
export function fromTraverse(res: TraverseResponse): WalkModel {
  const nodes = new Map<string, XNode>();
  for (const n of res.nodes) {
    if (n.entity === res.seed || nodes.has(n.entity)) continue;
    nodes.set(n.entity, {
      entity: n.entity,
      hop: n.hop,
      via_co_occur: n.via_co_occur,
      via_relation: n.via_relation || "",
      via_direction: n.via_direction || "",
      ...readFrom(n),
      via_provenance: n.via_provenance || "",
      valid_from: n.valid_from || "",
      valid_to: n.valid_to || "",
      community_id: n.community_id ?? null,
      path: n.path && n.path.length ? n.path : [res.seed, n.entity],
      parent: parentFromPath(n, res.seed),
      origin: "walk",
      hub: Boolean(n.hub),
      ...(n.chain?.length ? { chain: n.chain } : {}),
      ...(n.entity_type ? { entity_type: n.entity_type } : {}),
    });
  }
  return { seed: res.seed, seedCommunityId: res.seed_community_id ?? null, nodes, truncated: Boolean(res.truncated) };
}

/** A closure answer as a model: a walk tree by hop, each node with its chain. */
export function fromClosure(res: TraverseResponse, relation: string, direction: "out" | "in"): WalkModel {
  return { ...fromTraverse(res), closure: { relation, direction } };
}

/** The arrow of a closure's fact: "-r->", or "-r (read from s)->" for a fact read from the
 *  relation's inverse s. Both names print as registered, as `loom ontology closure` prints
 *  them, so one arrow never mixes `depends_on` with "needed by". */
function arrow(relation: string, fact: Pick<PathEdge, "via_inverse" | "read_from"> | undefined): string {
  const read = fact?.via_inverse && fact.read_from ? ` (read from ${fact.read_from})` : "";
  return ` -${relation}${read}-> `;
}

/** The chain to a closure node in the facts' served direction: "a -r-> b -r-> c", read
 *  from the seed for "out" and towards it for "in", each arrow marked as its fact is. */
export function viaText(n: Pick<XNode, "path" | "chain">, closure: NonNullable<WalkModel["closure"]>): string {
  // The fact from path[i] to path[i + 1] is chain[i].
  const arrows = n.path.slice(1).map((_, i) => arrow(closure.relation, n.chain?.[i]));
  const names = [...n.path];
  if (closure.direction === "in") {
    names.reverse();
    arrows.reverse();
  }
  return names.map((name, i) => (i ? arrows[i - 1] + name : name)).join("");
}

/** Each fact of a closure node's chain as the closure serves it, under the relation it
 *  follows: subject -r-> object, the arrow marked when the fact is read from the
 *  relation's inverse. */
export function chainFacts(chain: readonly PathEdge[], relation: string): string[] {
  return chain.map((e) =>
    e.direction === "in"
      ? `${e.entity_b}${arrow(relation, e)}${e.entity_a}`
      : `${e.entity_a}${arrow(relation, e)}${e.entity_b}`,
  );
}

/** A found `facts.path` as a model: one chain, `entity_a` the root, each
 *  node hanging off the one before it, so the outline and the inspector
 *  read a path exactly as they read a walk. Null when no path was found. */
export function fromPath(res: PathResponse): WalkModel | null {
  if (!res.found || res.path.length < 2) return null;
  const nodes = new Map<string, XNode>();
  for (let i = 1; i < res.path.length; i++) {
    const e = res.edges[i - 1];
    const entity = res.path[i];
    if (nodes.has(entity) || entity === res.path[0]) continue;
    nodes.set(entity, {
      entity,
      hop: i,
      via_co_occur: e?.co_occur ?? 0,
      via_relation: e?.relation || "",
      via_direction: e?.direction || "",
      ...(e ? readFrom(e) : {}),
      via_provenance: "",
      valid_from: e?.valid_from || "",
      valid_to: e?.valid_to || "",
      community_id: null,
      path: res.path.slice(0, i + 1),
      parent: res.path[i - 1],
      origin: "walk",
    });
  }
  return { seed: res.path[0], seedCommunityId: null, nodes, truncated: false };
}

interface ExpandResult {
  model: WalkModel;
  /** Entities appended under the parent, strongest first. */
  added: string[];
  /** Neighbours the server returned that the tree already held. */
  known: number;
  /** True when the 200-node cap cut the new children short. */
  capped: boolean;
}

/** Append one hop of neighbours under `parent` (expand in place). Entities already in the
 *  tree are skipped — the visited set is global, so the picture stays a tree — and the
 *  cap keeps the strongest. */
export function expandModel(m: WalkModel, parent: string, related: RelatedEntity[], perHop: number): ExpandResult {
  const parentNode = parent === m.seed ? null : m.nodes.get(parent);
  if (parent !== m.seed && !parentNode) return { model: m, added: [], known: 0, capped: false };
  const hop = parentNode ? parentNode.hop + 1 : 1;
  const path = parentNode ? parentNode.path : [m.seed];
  const fresh = [...related]
    .filter((r) => r.entity !== m.seed && !m.nodes.has(r.entity))
    .sort((a, b) => b.co_occur - a.co_occur)
    .slice(0, perHop);
  const known = related.length - related.filter((r) => r.entity !== m.seed && !m.nodes.has(r.entity)).length;
  const room = Math.max(0, NODE_CAP - m.nodes.size);
  const kept = fresh.slice(0, room);
  const capped = kept.length < fresh.length;
  if (kept.length === 0) return { model: capped ? { ...m, truncated: true } : m, added: [], known, capped };
  const nodes = new Map(m.nodes);
  for (const r of kept) {
    nodes.set(r.entity, {
      entity: r.entity,
      hop,
      via_co_occur: r.co_occur,
      via_relation: "",
      via_direction: r.role === "subject" ? "out" : r.role === "object" ? "in" : "",
      via_provenance: "",
      valid_from: "",
      valid_to: "",
      community_id: null,
      path: [...path, r.entity],
      parent,
      origin: "expand",
      ...(r.entity_type ? { entity_type: r.entity_type } : {}),
    });
  }
  return { model: { ...m, nodes, truncated: m.truncated || capped }, added: kept.map((r) => r.entity), known, capped };
}

/** Whether an edge passes the relation / provenance chips. An edge with
 *  no relation (a co-mention) fails a relation filter; one with no
 *  provenance fails a provenance filter — the chips describe typed edges. */
function edgePasses(n: XNode, f: EdgeFilters): boolean {
  if (f.relations.size && !f.relations.has(n.via_relation)) return false;
  if (f.provenance.size && !(isProvenance(n.via_provenance) && f.provenance.has(n.via_provenance))) return false;
  return true;
}

export interface VisibleTree {
  /** Nodes drawn, in the model's order. */
  nodes: XNode[];
  /** For a collapsed node still drawn: how many descendants it hides. */
  hiddenUnder: Map<string, number>;
  /** How many nodes the chips removed (pinned ones excepted). */
  filteredOut: number;
}

/** The tree after facets, collapse and pins. A node is drawn when its
 *  whole chain passes the chips (or it is pinned, which also keeps its
 *  ancestors) and no ancestor is collapsed. */
export function visibleNodes(m: WalkModel, f: EdgeFilters, collapsed: Set<string>, pinned: Set<string>): VisibleTree {
  const keep = new Set<string>();
  // Pinned nodes and their ancestors bypass the chips.
  for (const p of pinned) {
    const n = m.nodes.get(p);
    if (!n) continue;
    for (const e of n.path.slice(1)) keep.add(e);
  }
  const passes = new Map<string, boolean>();
  const passChain = (n: XNode): boolean => {
    const cached = passes.get(n.entity);
    if (cached !== undefined) return cached;
    let ok = keep.has(n.entity) || edgePasses(n, f);
    if (ok && n.parent && n.parent !== m.seed) {
      const p = m.nodes.get(n.parent);
      ok = p ? passChain(p) : false;
    }
    passes.set(n.entity, ok);
    return ok;
  };
  const hiddenUnder = new Map<string, number>();
  const out: XNode[] = [];
  let filteredOut = 0;
  for (const n of m.nodes.values()) {
    if (!passChain(n)) {
      filteredOut++;
      continue;
    }
    // An ancestor collapsed: count it under the nearest collapsed ancestor.
    const anc = n.path.slice(1, -1).find((e) => collapsed.has(e));
    if (anc !== undefined) {
      hiddenUnder.set(anc, (hiddenUnder.get(anc) || 0) + 1);
      continue;
    }
    if (collapsed.has(m.seed) && n.hop >= 1) {
      hiddenUnder.set(m.seed, (hiddenUnder.get(m.seed) || 0) + 1);
      continue;
    }
    out.push(n);
  }
  return { nodes: out, hiddenUnder, filteredOut };
}

/** Children by parent, each list strongest first. */
export function childrenIndex(nodes: XNode[]): Map<string, XNode[]> {
  const children = new Map<string, XNode[]>();
  for (const n of nodes) {
    const p = n.parent ?? "";
    children.set(p, [...(children.get(p) || []), n]);
  }
  for (const list of children.values()) list.sort((a, b) => b.via_co_occur - a.via_co_occur);
  return children;
}

/** Depth-first tree order from the seed, for the outline. */
export function outlineOrder(seed: string, children: Map<string, XNode[]>): XNode[] {
  const out: XNode[] = [];
  const seen = new Set<string>();
  const visit = (entity: string) => {
    for (const c of children.get(entity) || []) {
      if (seen.has(c.entity)) continue;
      seen.add(c.entity);
      out.push(c);
      visit(c.entity);
    }
  };
  visit(seed);
  return out;
}

/** The relations the model's typed edges carry, most frequent first. */
export function relationsIn(m: WalkModel | null): Array<{ relation: string; count: number }> {
  if (!m) return [];
  const counts = new Map<string, number>();
  for (const n of m.nodes.values())
    if (n.via_relation) counts.set(n.via_relation, (counts.get(n.via_relation) || 0) + 1);
  return [...counts.entries()].map(([relation, count]) => ({ relation, count })).sort((a, b) => b.count - a.count);
}

/** Path syntax in the omnibox: `a → b`, `a -> b`. Null when the text is a
 *  single seed. Both ends are lower-cased the way the server canonicalises. */
export function parsePathQuery(text: string): { a: string; b: string } | null {
  const m = /^(.+?)\s*(?:→|->)\s*(.+)$/.exec(text.trim());
  if (!m) return null;
  const a = m[1].trim().toLowerCase();
  const b = m[2].trim().toLowerCase();
  return a && b && a !== b ? { a, b } : null;
}

/** Entities matching a typed query: prefix matches first, then substring matches, each
 *  group in the taxonomy's order, at most `cap`. An empty query matches nothing. */
export function matchEntities(entities: TaxonomyEntry[], q: string, cap: number): TaxonomyEntry[] {
  if (!q) return [];
  const pre = entities.filter((e) => e.value.startsWith(q));
  const sub = entities.filter((e) => !e.value.startsWith(q) && e.value.includes(q));
  return [...pre, ...sub].slice(0, cap);
}

export function relationLabel(relation: string): string {
  return relation.replace(/_/g, " ");
}

/** The mark of a fact or an edge read from its relation's inverse `name`: it is stored
 *  the other way, under that name. */
export function readFromText(name: string): string {
  return `read from ${relationLabel(name)}`;
}

/** A node's canvas label: "checkout (microservice)" under a Type pick, else the name alone. */
export function nodeLabel(n: Pick<XNode, "entity" | "entity_type">): string {
  return n.entity_type ? `${n.entity} (${n.entity_type})` : n.entity;
}

export function shorten(s: string, n: number): string {
  return s.length > n ? `${s.slice(0, n - 1)}…` : s;
}

/** Today as YYYY-MM-DD, for the as-of input's upper bound. */
export function today(): string {
  return new Date().toISOString().slice(0, 10);
}

/** An as-of day as the instant the server replays: the end of that day. */
export function asOfInstant(asOf: string): string | undefined {
  return asOf ? `${asOf}T23:59:59` : undefined;
}
