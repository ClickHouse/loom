/** The document view's Links section without its view: the `links` its controls send, an
 *  answer's links grouped by hop, its derived links apart, the words for a link, a node and
 *  each cut, and a page a cut's `next` served merged into the graph read before it. */
import type {
  AppliedOption,
  DerivedEdge,
  DerivedWarning,
  LinkDirection,
  LinkEdge,
  LinkGraph,
  LinkNode,
  LinksRequest,
} from "../api/knowledge";
import { type DocsTextKey, docsText, linkedName } from "./docsText";
import { isRecordNode } from "./findings";
import { fmtInt } from "./format";

export interface LinksControls {
  /** The dashboard walks two hops at most: a deeper read would be clamped by the server. */
  depth: 1 | 2;
  direction: LinkDirection;
  /** Also the leads (`authority: "all"`). */
  leads: boolean;
  /** Empty: every relation. */
  relations: string[];
  /** Also the links the namespace's derived rules compute at read. */
  derived: boolean;
}

export const DEFAULT_CONTROLS: LinksControls = {
  depth: 1,
  direction: "both",
  leads: false,
  relations: [],
  derived: false,
};

/** The `links` the controls send: only what differs from the server's defaults, so the
 *  default view sends `{}` and reads what a fetch naming no option reads. */
export function linksBody(c: LinksControls): LinksRequest {
  return {
    ...(c.relations.length > 0 ? { relations: c.relations } : {}),
    ...(c.direction !== "both" ? { direction: c.direction } : {}),
    ...(c.leads ? { authority: "all" as const } : {}),
    ...(c.depth > 1 ? { depth: c.depth } : {}),
    ...(c.derived ? { derived: true } : {}),
  };
}

const isDerived = (e: LinkEdge): e is DerivedEdge => e.derived === true;

/** The graph with its stored links alone and the nodes they reach: the section lists the
 *  derived ones apart. The server lists the nodes only a derived link reaches after the
 *  stored ones, apart from them by namespace and address, but a link names its ends by
 *  address alone, so each end is kept at its first node. The document read stays when no
 *  stored link names it. */
export function storedLinks(g: LinkGraph): LinkGraph {
  const edges = g.edges.filter((e) => !isDerived(e));
  const ends = new Set(edges.flatMap((e) => [e.from, e.to]));
  // `delete` answers true once per address, so a later node there is left out.
  return { ...g, nodes: g.nodes.filter((n) => ends.delete(n.address) || n.hop === 0), edges };
}

/** A read's derived links as the section shows them: the derived edges in the answer's
 *  order, the answer's nodes, which name each link's far end and the items its path
 *  passed, and why a rule answered fewer; or not applied by the server. `filtered`: the
 *  read named relations, and the server applies only the rules among them. */
export type DerivedState =
  | { kind: "not_applied" }
  | { kind: "read"; edges: DerivedEdge[]; nodes: LinkNode[]; warnings: DerivedWarning[]; filtered: boolean };

/** The derived links of an answer to `links.derived`, read with a relation filter when
 *  `filtered`. A server that predates derived rules names `links.derived` in `ignored_args`
 *  and answers without `derived_warnings`, which every server that computed them sends:
 *  either one is a read not applied, never one that found none. (A server that ignores
 *  `links` whole serves no graph at all.) */
export function derivedState(g: LinkGraph, ignored: readonly string[], filtered: boolean): DerivedState {
  if (ignored.includes("links.derived") || !g.derived_warnings) return { kind: "not_applied" };
  return { kind: "read", edges: g.edges.filter(isDerived), nodes: g.nodes, warnings: g.derived_warnings, filtered };
}

const WARNING_WORDS = new Map<string, DocsTextKey>([
  ["relation_retired", "ui.item_links.derived.relation_retired"],
  ["nodes", "ui.item_links.derived.nodes"],
  ["seeds", "ui.item_links.derived.seeds"],
  ["hub", "ui.item_links.derived.hub"],
  ["rules_capped", "ui.item_links.derived.rules_capped"],
  ["rule_unreadable", "ui.item_links.derived.rule_unreadable"],
  ["rule_too_long", "ui.item_links.derived.rule_too_long"],
]);

/** A derived rule's warning in words; null for a reason this build has none for, which the
 *  section shows by its code. */
export function derivedWarningWords(w: DerivedWarning): string | null {
  const key = WARNING_WORDS.get(w.reason);
  return key ? docsText(key, { rule: w.rule, relation: w.relation }) : null;
}

/** A node as a row names it on a page of `pageNs`: its title, else its address. */
export const nodeName = (n: LinkNode, pageNs: string) =>
  linkedName({ namespace: n.namespace, source_uri: n.address, title: n.title }, pageNs);

/** Whether a node opens in the Library: an entity has no namespace to open it in, a deleted
 *  item is not there, and a finding's record is read as a record, not a document. */
export const opensInLibrary = (n: LinkNode) =>
  !!n.namespace && !isRecordNode(n) && (n.state === "live" || n.state === "revised");

/** A derived link as its row draws it: the node at its far end and the name the row shows
 *  for it, the names of the items its path passed, and a key that adds the link's place in
 *  the read. */
export interface DerivedRow {
  edge: DerivedEdge;
  node: LinkNode | undefined;
  name: string;
  passed: string[];
  key: string;
}

/** The rows of a read's derived links on a page of `pageNs`. The server keys a rule's ends
 *  by namespace and address, but the link names them by address alone, so two namespaces
 *  that hold one address answer two links otherwise alike: an address more than one of the
 *  answer's nodes holds names no node, and its row shows the address and opens nothing. */
export function derivedRows(edges: readonly DerivedEdge[], nodes: readonly LinkNode[], pageNs: string): DerivedRow[] {
  const byAddress = new Map<string, LinkNode | null>();
  for (const n of nodes) byAddress.set(n.address, byAddress.has(n.address) ? null : n);
  const named = (address: string) => {
    const node = byAddress.get(address) ?? undefined;
    return { node, name: node ? nodeName(node, pageNs) : address };
  };
  return edges.map((edge, at) => ({
    edge,
    ...named(edge.to),
    passed: edge.via.map((address) => named(address).name),
    key: `${edge.relation}|${edge.to}|${at}`,
  }));
}

/** A link as its hop lists it, with the node at its far end and the name the row shows
 *  for it. `first`: the row that lists the node in the hop that reached it, which shows the
 *  node's cut once. */
export interface LinkRow {
  edge: LinkEdge;
  node: LinkNode;
  name: string;
  first: boolean;
}

/** A row's key: one logical link, as read from the node nearer the document. */
export const rowKey = ({ edge }: LinkRow) => `${edge.from}|${edge.relation}|${edge.direction}|${edge.to}`;

const rank = (e: LinkEdge) => (e.authority === "strong" ? 0 : 1);
const byRow = (a: LinkRow, b: LinkRow) =>
  rank(a.edge) - rank(b.edge) || a.edge.relation.localeCompare(b.edge.relation) || a.name.localeCompare(b.name);

/** The links by hop, nearest first, each hop strong before lead, then by relation, then by
 *  the far node's name as the row shows it on a page of `pageNs`. The far end is the one
 *  the edge's `direction` points away from the node it was read at; the answer lists every
 *  edge's ends. */
export function hopGroups(g: LinkGraph, pageNs: string): { hop: number; rows: LinkRow[] }[] {
  const nodes = new Map(g.nodes.map((n) => [n.address, n]));
  const byHop = new Map<number, LinkRow[]>();
  for (const edge of g.edges) {
    const node = nodes.get(edge.direction === "out" ? edge.to : edge.from);
    if (!node) continue;
    const rows = byHop.get(edge.hop) ?? [];
    rows.push({ edge, node, name: nodeName(node, pageNs), first: false });
    byHop.set(edge.hop, rows);
  }
  const groups = [...byHop].sort(([a], [b]) => a - b).map(([hop, rows]) => ({ hop, rows: rows.sort(byRow) }));
  const listed = new Set<string>();
  for (const row of groups.flatMap((group) => group.rows)) {
    row.first = row.edge.hop === row.node.hop && !listed.has(row.node.address);
    if (row.first) listed.add(row.node.address);
  }
  return groups;
}

/** A hop's heading: "Directly linked", "Two steps away", "3 steps away". */
export function hopHeading(hop: number): string {
  if (hop === 1) return docsText("ui.item_links.hop_direct");
  return hop === 2 ? docsText("ui.item_links.hop_two") : docsText("ui.item_links.hop_more", { n: String(hop) });
}

/** The relations the graph's links read as, sorted, each once. */
export function relationsSeen(g: LinkGraph): string[] {
  return [...new Set(g.edges.map((e) => e.relation))].sort((a, b) => a.localeCompare(b));
}

/** "fixed_by · incoming", and "· asserted by 2" when more than one asserts it. */
export function edgeWords(e: LinkEdge): string {
  const words = [e.relation, docsText(e.direction === "out" ? "ui.item_links.edge_out" : "ui.item_links.edge_in")];
  if (e.asserters.length > 1) words.push(docsText("ui.item_links.asserter_count", { n: fmtInt(e.asserters.length) }));
  return words.join(" · ");
}

/** A node's state as its badge says it; "" for a live one. */
export function nodeStateWord(n: LinkNode): string {
  return n.state === "live" ? "" : docsText(`ui.item_links.state.${n.state}`);
}

/** Why a node's links were not all served: more links past a limit, uncounted since the
 *  section sends no `limit`, or a hub's count, which the dashboard never expands; "" for a
 *  node served whole. */
export function nodeCutLine(n: LinkNode): string {
  if (n.cut?.reason === "hub") {
    const degree = `${fmtInt(n.degree ?? 0)}${n.degree_bounded ? "+" : ""}`;
    return docsText("ui.item_links.hub", { n: degree });
  }
  return n.cut?.reason === "limit" ? docsText("ui.item_links.node_cut") : "";
}

/** Where the server stopped the graph; "" for a whole one. */
export function graphCutLine(g: LinkGraph): string {
  if (!g.cut) return "";
  return docsText(g.cut.reason === "nodes" ? "ui.item_links.cut_nodes" : "ui.item_links.cut_reply");
}

/** The depth the server walked when it walked less than asked; "" when it walked it all. */
export function depthClampLine(applied: readonly AppliedOption[]): string {
  const depth = applied.find((a) => a.field === "links.depth");
  return depth ? docsText("ui.item_links.depth_clamped", { n: String(depth.served) }) : "";
}

/**
 * `g` with `page`, the answer of a cut's `next`, merged in: its edges, and its nodes not
 * yet listed. `at` is the address of the node whose cut was followed, absent for the
 * graph's own cut. A node's page reads that node alone, so its hops count from the node
 * and are moved to count from the document read; whatever the page leaves over continues
 * that node, never the graph, whose own cut it keeps. The graph's cut reads on from the
 * document read and is replaced by the page's.
 */
export function mergePage(g: LinkGraph, page: LinkGraph, at?: string): LinkGraph {
  const base = at === undefined ? 0 : (g.nodes.find((n) => n.address === at)?.hop ?? 0);
  const listed = new Set(g.nodes.map((n) => n.address));
  const added = page.nodes.filter((n) => !listed.has(n.address)).map((n) => ({ ...n, hop: n.hop + base }));
  let nodes = g.nodes;
  let cut = page.cut;
  if (at !== undefined) {
    const read = page.nodes.find((n) => n.hop === 0);
    const left = page.cut ? { reason: "limit" as const, next: page.cut.next } : read?.cut;
    nodes = g.nodes.map((n) => (n.address === at ? { ...n, cut: left, truncated: left !== undefined } : n));
    cut = g.cut;
  }
  const merged = [...nodes, ...added];
  return {
    nodes: merged,
    edges: [...g.edges, ...page.edges.map((e) => ({ ...e, hop: e.hop + base }))],
    truncated: cut !== undefined || merged.some((n) => n.truncated),
    cut,
  };
}
