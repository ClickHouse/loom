import { describe, expect, it } from "vitest";
import type { DerivedEdge, LinkEdge, LinkGraph, LinkNode, NextCall } from "../api/knowledge";
import depth2 from "../components/docs/linksDepth2.fixture.json";
import requests from "../components/docs/linksRequests.fixture.json";
import {
  DEFAULT_CONTROLS,
  derivedRows,
  derivedState,
  derivedWarningWords,
  depthClampLine,
  edgeWords,
  graphCutLine,
  hopGroups,
  hopHeading,
  linksBody,
  mergePage,
  nodeCutLine,
  nodeStateWord,
  relationsSeen,
  storedLinks,
} from "./itemLinks";

const DOC = "issues/1.md";

const node = (address: string, over: Partial<LinkNode> = {}): LinkNode => ({
  address,
  title: address.toUpperCase(),
  kind: "document",
  namespace: "team",
  state: "live",
  hop: 1,
  ...over,
});

const edge = (from: string, to: string, over: Partial<LinkEdge> = {}): LinkEdge => ({
  from,
  to,
  relation: "references",
  direction: "out",
  authority: "strong",
  basis: "declared",
  asserters: ["field:refs"],
  attributes: {},
  validity: {},
  hop: 1,
  ...over,
});

const next = (cursor: string): NextCall => ({
  op: "knowledge.get",
  arguments: { namespace: "team", source_uri: DOC, links: { cursor } },
});

const graph = (nodes: LinkNode[], edges: LinkEdge[], over: Partial<LinkGraph> = {}): LinkGraph => ({
  nodes: [node(DOC, { hop: 0 }), ...nodes],
  edges,
  truncated: false,
  ...over,
});

describe("linksBody", () => {
  it("sends nothing for the default view, so it reads what a fetch naming no option reads", () => {
    expect(linksBody(DEFAULT_CONTROLS)).toEqual({});
  });

  it("sends each control that differs from the server's default, and only that one", () => {
    expect(linksBody({ ...DEFAULT_CONTROLS, leads: true })).toEqual({ authority: "all" });
    expect(linksBody({ ...DEFAULT_CONTROLS, depth: 2 })).toEqual({ depth: 2 });
    expect(linksBody({ ...DEFAULT_CONTROLS, direction: "out" })).toEqual({ direction: "out" });
    expect(linksBody({ ...DEFAULT_CONTROLS, relations: ["fixes"] })).toEqual({ relations: ["fixes"] });
    expect(linksBody({ ...DEFAULT_CONTROLS, derived: true })).toEqual({ derived: true });
  });

  it("builds each request body of the fixture the server parity test sends", () => {
    for (const entry of requests) {
      const controls = { ...DEFAULT_CONTROLS, ...(entry.controls as Partial<typeof DEFAULT_CONTROLS>) };
      expect({ links: linksBody(controls) }, entry.name).toEqual(entry.body);
    }
  });
});

describe("derived links", () => {
  const derived = (to: string, via: string[] = []): DerivedEdge => ({
    ...edge(DOC, to, { relation: "fix_lines", basis: "inferred", asserters: [], hop: via.length + 1 }),
    derived: true,
    via,
    projected: { target_branch: ["main"] },
  });
  const both = graph(
    [node("a.md"), node("b.md"), node("c.md", { hop: 2 })],
    [edge(DOC, "a.md"), derived("b.md"), derived("c.md", ["b.md"])],
    { derived_warnings: [] },
  );

  it("keeps the stored links and their nodes in the graph the hops list, and the derived ones apart in the answer's order", () => {
    expect(storedLinks(both).edges.map((e) => e.to)).toEqual(["a.md"]);
    expect(storedLinks(both).nodes).toEqual(both.nodes.slice(0, 2));
    expect(derivedState(both, [], false)).toEqual({
      kind: "read",
      edges: both.edges.slice(1),
      nodes: both.nodes,
      warnings: [],
      filtered: false,
    });
    expect(derivedState(both, [], true)).toMatchObject({ kind: "read", filtered: true });
  });

  it("keeps a stored link's own node where a derived link reaches its address in another namespace", () => {
    // The server lists the derived walk's nodes after the stored ones, apart by namespace.
    const g = graph(
      [
        node("a.md"),
        node("a.md", { namespace: "ops" }),
        node("b.md", { namespace: "ops" }),
        node(DOC, { namespace: "ops" }),
      ],
      [edge(DOC, "a.md"), derived("a.md"), derived("b.md"), derived(DOC)],
      { derived_warnings: [] },
    );
    const stored = storedLinks(g);
    expect(stored.nodes).toEqual(g.nodes.slice(0, 2));
    expect(hopGroups(stored, "team")[0].rows.map((r) => [r.node.namespace, r.node.address])).toEqual([
      ["team", "a.md"],
    ]);
    // A later page's stored node at an address only a derived link reached is added.
    const page = graph([node("b.md")], [edge(DOC, "b.md")]);
    expect(mergePage(stored, page).nodes.map((n) => `${n.namespace}/${n.address}`)).toEqual([
      `team/${DOC}`,
      "team/a.md",
      "team/b.md",
    ]);
  });

  it("names a derived link's ends and the items its path passed by the answer's nodes, an address two namespaces hold by itself", () => {
    const nodes = [
      node(DOC, { hop: 0 }),
      node("a.md", { title: "" }),
      node("b.md", { title: "", namespace: "ops" }),
      node("c.md", { hop: 2 }),
      node("c.md", { hop: 2, namespace: "ops" }),
    ];
    const edges = [derived("b.md", ["a.md"]), derived("c.md", ["b.md"]), derived("c.md", ["b.md"]), derived("d.md")];
    const rows = derivedRows(edges, nodes, "team");
    expect(rows.map((r) => [r.node?.namespace, r.name, r.passed])).toEqual([
      ["ops", "ops/b.md", ["a.md"]],
      [undefined, "c.md", ["ops/b.md"]],
      [undefined, "c.md", ["ops/b.md"]],
      [undefined, "d.md", []],
    ]);
    expect(new Set(rows.map((r) => r.key)).size).toBe(rows.length);
  });

  it("reads an answer that names `links.derived` as ignored, or that has no warnings list, as not applied", () => {
    expect(derivedState(both, ["links.derived"], false)).toEqual({ kind: "not_applied" });
    const { derived_warnings: _, ...older } = both;
    expect(derivedState(older, [], true)).toEqual({ kind: "not_applied" });
  });

  it("words each reason it knows and leaves another to its code", () => {
    expect(derivedWarningWords({ rule: "fix_lines", reason: "relation_retired", relation: "backport" })).toBe(
      "fix_lines answers nothing: its relation backport was retired.",
    );
    expect(derivedWarningWords({ rule: "fix_lines", reason: "nodes", relation: "" })).toBe(
      "fix_lines stopped at the node limit.",
    );
    for (const reason of ["a_later_reason", "constructor"])
      expect(derivedWarningWords({ rule: "fix_lines", reason, relation: "" })).toBeNull();
  });
});

describe("hopGroups", () => {
  it("lists each hop nearest first, strong before lead, then by relation, then by name", () => {
    const g = graph(
      [node("a.md"), node("b.md"), node("c.md"), node("d.md", { hop: 2 })],
      [
        edge(DOC, "c.md", { authority: "lead" }),
        edge(DOC, "b.md", { relation: "blocks" }),
        edge("a.md", DOC, { direction: "in", relation: "referenced_by" }),
        edge("d.md", "a.md", { direction: "in", hop: 2 }),
      ],
    );
    const groups = hopGroups(g, "team");
    expect(groups.map((x) => x.hop)).toEqual([1, 2]);
    // The far end is the node the edge points away from: `to` going out, `from` coming in.
    expect(groups[0].rows.map((r) => [r.node.address, r.edge.authority])).toEqual([
      ["b.md", "strong"],
      ["a.md", "strong"],
      ["c.md", "lead"],
    ]);
    expect(groups[1].rows.map((r) => r.node.address)).toEqual(["d.md"]);
  });

  it("names and orders the rows by the name each shows: an untitled node of another namespace with its namespace", () => {
    const g = graph(
      [node("p.md", { title: "" }), node("x.md", { title: "", namespace: "ops" }), node("a.md", { title: "Zeta" })],
      [edge(DOC, "p.md"), edge(DOC, "x.md"), edge(DOC, "a.md")],
    );
    expect(hopGroups(g, "team")[0].rows.map((r) => r.name)).toEqual(["ops/x.md", "p.md", "Zeta"]);
  });

  it("marks the one row that shows a node's cut: its first in the hop that reached it", () => {
    const g = graph(
      [node("a.md"), node("b.md")],
      [
        edge(DOC, "a.md"),
        edge(DOC, "a.md", { relation: "blocks" }),
        edge(DOC, "b.md"),
        // A link between two nodes of the first hop, served at the second.
        edge("a.md", "b.md", { hop: 2 }),
      ],
    );
    const rows = hopGroups(g, "team").flatMap((x) =>
      x.rows.map((r) => `${r.edge.hop}:${r.edge.relation}:${r.node.address}:${r.first}`),
    );
    expect(rows).toEqual([
      "1:blocks:a.md:true",
      "1:references:a.md:false",
      "1:references:b.md:true",
      "2:references:b.md:false",
    ]);
  });

  it("lists every node and every edge of a two-hop answer once, under the hop it was served at", () => {
    const g = depth2.graph as LinkGraph;
    const groups = hopGroups(g, "pub");
    const listed = groups.flatMap((x) => x.rows.map((r) => [x.hop, r.node.address]));
    expect(listed).toEqual([
      [1, "changes/7.md"],
      [1, "changes/12.md"],
      [2, "changes/9.md"],
      [2, "changes/8.md"],
    ]);
    expect(groups.flatMap((x) => x.rows).length).toBe(g.edges.length);
  });
});

describe("words", () => {
  it("heads each hop", () => {
    expect([1, 2, 3].map(hopHeading)).toEqual(["Directly linked", "Two steps away", "3 steps away"]);
  });

  it("says the relation, the direction and how many assert a link when more than one does", () => {
    expect(edgeWords(edge("a.md", DOC, { relation: "fixed_by", direction: "in" }))).toBe("fixed_by · incoming");
    expect(edgeWords(edge(DOC, "a.md", { relation: "fixes", asserters: ["field:fixes", "stated:text"] }))).toBe(
      "fixes · outgoing · asserted by 2",
    );
  });

  it("names a node's state, nothing for a live one", () => {
    expect(
      ["live", "revised", "gone", "unresolved"].map((state) =>
        nodeStateWord(node("a.md", { state } as Partial<LinkNode>)),
      ),
    ).toEqual(["", "Revised", "Deleted", "Not found"]);
  });

  it("relations are listed sorted, each once", () => {
    const g = graph(
      [node("a.md"), node("b.md")],
      [edge(DOC, "b.md", { relation: "fixes" }), edge(DOC, "a.md"), edge(DOC, "b.md")],
    );
    expect(relationsSeen(g)).toEqual(["fixes", "references"]);
  });
});

describe("cuts", () => {
  it("words a node's cut at a limit and a hub's, never a node served whole", () => {
    expect(nodeCutLine(node("a.md", { cut: { reason: "limit", next: next("c") } }))).toBe("More links");
    const hub = (degree_bounded: boolean) =>
      node("a.md", { hub: true, degree: 1200, degree_bounded, cut: { reason: "hub", next: next("h") } });
    expect(nodeCutLine(hub(true))).toBe("Hub: 1,200+ links, not expanded");
    expect(nodeCutLine(hub(false))).toBe("Hub: 1,200 links, not expanded");
    expect(nodeCutLine(node("a.md"))).toBe("");
  });

  it("words the graph's cut by its reason, and a depth the server walked short", () => {
    expect(graphCutLine(graph([], [], { cut: { reason: "nodes", next: next("n") } }))).toBe(
      "Stopped at the node limit.",
    );
    expect(graphCutLine(graph([], [], { cut: { reason: "reply_budget", next: next("r") } }))).toBe(
      "Stopped at the reply size limit.",
    );
    expect(graphCutLine(graph([], []))).toBe("");
    const clamp = { field: "links.depth", requested: 2, served: 1, setting: "knowledge_links_traverse_max_hops" };
    expect(depthClampLine([clamp])).toBe("Depth limited to 1 by this server.");
    expect(depthClampLine([{ field: "limit", requested: 5, served: 2 }])).toBe("");
  });
});

describe("mergePage", () => {
  it("appends the page of the graph's cut and takes its cut, the document read listed once", () => {
    const first = graph([node("a.md")], [edge(DOC, "a.md")], {
      truncated: true,
      cut: { reason: "nodes", next: next("n1") },
    });
    const page = graph([node("b.md")], [edge(DOC, "b.md")], {
      truncated: true,
      cut: { reason: "nodes", next: next("n2") },
    });
    const merged = mergePage(first, page);
    expect(merged.nodes.map((n) => n.address)).toEqual([DOC, "a.md", "b.md"]);
    expect(merged.edges.map((e) => e.to)).toEqual(["a.md", "b.md"]);
    expect(merged.cut?.next).toEqual(next("n2"));
    const last = mergePage(merged, graph([], []));
    expect(last.cut).toBeUndefined();
    expect(last.truncated).toBe(false);
  });

  it("moves a node's page to count hops from the document, and keeps what it leaves over on that node", () => {
    const first = graph(
      [node("a.md", { truncated: true, cut: { reason: "limit", next: next("a1") } })],
      [edge(DOC, "a.md")],
      { truncated: true, cut: { reason: "nodes", next: next("n1") } },
    );
    // The node's page reads it alone: it is hop 0 there, its links hop 1.
    const page: LinkGraph = {
      nodes: [node("a.md", { hop: 0 }), node("x.md")],
      edges: [edge("a.md", "x.md")],
      truncated: true,
      cut: { reason: "nodes", next: next("a2") },
    };
    const merged = mergePage(first, page, "a.md");
    expect(merged.nodes.map((n) => [n.address, n.hop])).toEqual([
      [DOC, 0],
      ["a.md", 1],
      ["x.md", 2],
    ]);
    expect(merged.edges.map((e) => [e.to, e.hop])).toEqual([
      ["a.md", 1],
      ["x.md", 2],
    ]);
    // The page's cut continues the node; the graph's own cut stays.
    expect(merged.nodes[1].cut).toEqual({ reason: "limit", next: next("a2") });
    expect(merged.cut?.next).toEqual(next("n1"));
    const done = mergePage(merged, { nodes: [node("a.md", { hop: 0 })], edges: [], truncated: false }, "a.md");
    expect(done.nodes[1].cut).toBeUndefined();
    expect(done.nodes[1].truncated).toBe(false);
    expect(done.truncated).toBe(true); // the graph's own cut
  });
});
