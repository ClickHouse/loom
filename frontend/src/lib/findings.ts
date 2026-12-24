/** An agent's finding among a document's links: a link between an item and a typed record an
 *  agent wrote about it, which a person who administers the record's namespace confirms into
 *  a decided link (docs/features/memory/writing.md#findings-as-links). */
import type { LinkEdge, LinkGraph, LinkNode } from "../api/knowledge";

/** The scheme of a typed record's address: `record:<namespace>/<schema>/<key>`. */
export const RECORD_SCHEME = "record:";

/** A typed record's node: no document stands at its address, so nothing opens it. */
export const isRecordNode = (n: LinkNode) => n.kind === "record";

export interface Finding {
  /** The record end's address. */
  recordAddress: string;
  /** The record node's namespace: its admins confirm the finding. */
  recordNamespace: string;
  /** The record's title as its node shows it, else its address. */
  recordLabel: string;
  /** The other end: the item the finding is about. */
  itemAddress: string;
  /** That item's title as its node shows it, else its address. */
  itemLabel: string;
  /** The actors of its `agent:` asserters. */
  agents: string[];
  /** The actors of its `person:` asserters: the people who confirmed it. */
  confirmers: string[];
  /** A person decided it. */
  decided: boolean;
}

/** What follows `prefix` in each asserter that starts with it. */
const named = (asserters: readonly string[], prefix: string) =>
  asserters.filter((a) => a.startsWith(prefix)).map((a) => a.slice(prefix.length));

/**
 * The finding `edge` is, or null. An edge is one when it is stored rather than derived,
 * exactly one of its ends is a record whose node `nodes` holds, and an agent asserts it.
 * Either end may be the record: a link reads from the side nearer the document read.
 */
export function findingOf(edge: LinkEdge, nodes: ReadonlyMap<string, LinkNode>): Finding | null {
  const toRecord = edge.to.startsWith(RECORD_SCHEME);
  if (edge.derived || toRecord === edge.from.startsWith(RECORD_SCHEME)) return null;
  const [recordAddress, itemAddress] = toRecord ? [edge.to, edge.from] : [edge.from, edge.to];
  const record = nodes.get(recordAddress);
  const agents = named(edge.asserters, "agent:");
  if (!record || agents.length === 0) return null;
  return {
    recordAddress,
    recordNamespace: record.namespace,
    recordLabel: record.title || recordAddress,
    itemAddress,
    itemLabel: nodes.get(itemAddress)?.title || itemAddress,
    agents,
    confirmers: named(edge.asserters, "person:"),
    decided: edge.basis === "decided",
  };
}

/** Each finding among the graph's links, by its edge. */
export function findingsOf(g: LinkGraph): Map<LinkEdge, Finding> {
  const nodes = new Map(g.nodes.map((n) => [n.address, n]));
  const out = new Map<LinkEdge, Finding>();
  for (const edge of g.edges) {
    const finding = findingOf(edge, nodes);
    if (finding) out.set(edge, finding);
  }
  return out;
}
