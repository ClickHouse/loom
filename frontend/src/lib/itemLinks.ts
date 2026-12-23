/** The document view's Links section without its view: the `links` its controls send, an
 *  answer's links grouped by hop, the words for a link, a node and each cut, and a page a
 *  cut's `next` served merged into the graph read before it. */
import type { AppliedOption, LinkDirection, LinkEdge, LinkGraph, LinkNode, LinksRequest } from "../api/knowledge";
import { docsText, linkedName } from "./docsText";
import { fmtInt } from "./format";

export interface LinksControls {
  /** The dashboard walks two hops at most: a deeper read would be clamped by the server. */
  depth: 1 | 2;
  direction: LinkDirection;
  /** Also the leads (`authority: "all"`). */
  leads: boolean;
  /** Empty: every relation. */
  relations: string[];
}

export const DEFAULT_CONTROLS: LinksControls = { depth: 1, direction: "both", leads: false, relations: [] };

/** The `links` the controls send: only what differs from the server's defaults, so the
 *  default view sends `{}` and reads what a fetch naming no option reads. */
export function linksBody(c: LinksControls): LinksRequest {
  return {
    ...(c.relations.length > 0 ? { relations: c.relations } : {}),
    ...(c.direction !== "both" ? { direction: c.direction } : {}),
    ...(c.leads ? { authority: "all" as const } : {}),
    ...(c.depth > 1 ? { depth: c.depth } : {}),
  };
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
    const name = linkedName({ namespace: node.namespace, source_uri: node.address, title: node.title }, pageNs);
    const rows = byHop.get(edge.hop) ?? [];
    rows.push({ edge, node, name, first: false });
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
