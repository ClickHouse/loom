import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { LinkEdge, LinkGraph, LinkNode } from "../../api/knowledge";
import { axeViolations } from "../../test/axe";
import { renderAsRoles } from "../../test/renderAsRoles";
import { cleanup, render, screen, within } from "../../test/rtl";
import { LinksPanel } from "./LinksPanel";
import depth2 from "./linksDepth2.fixture.json";

const PLACE = { org: "acme", namespace: "team" };
const URI = "issues/101.md";

const node = (address: string, title: string, over: Partial<LinkNode> = {}): LinkNode => ({
  address,
  title,
  kind: "document",
  namespace: "team",
  state: "live",
  hop: 1,
  ...over,
});

const edge = (to: string, relation: string, over: Partial<LinkEdge> = {}): LinkEdge => ({
  from: URI,
  to,
  relation,
  direction: "out",
  authority: "strong",
  basis: "declared",
  asserters: [`field:${relation}`],
  attributes: {},
  validity: {},
  hop: 1,
  ...over,
});

const SEED = node(URI, "Checkout times out", { hop: 0 });
const graphOf = (nodes: LinkNode[], edges: LinkEdge[], over: Partial<LinkGraph> = {}): LinkGraph => ({
  nodes: [SEED, ...nodes],
  edges,
  truncated: false,
  ...over,
});

// Two strong links and a lead: the lead is served only to a read that asks for leads.
const STRONG = graphOf(
  [node("changes/7.md", "Batch price lookups"), node("specs/cart.md", "Cart spec")],
  [
    edge("changes/7.md", "fixed_by", { direction: "in", from: "changes/7.md", to: URI }),
    edge("specs/cart.md", "references"),
  ],
);
const WITH_LEAD = graphOf(
  [...STRONG.nodes.slice(1), node("notes/standup.md", "Standup notes")],
  [...STRONG.edges, edge("notes/standup.md", "mentions", { authority: "lead", basis: "stated" })],
);

type Body = Record<string, unknown> & { links?: Record<string, unknown> };
const json = (body: object, status = 200) => new Response(JSON.stringify(body), { status });

/** Answers each `knowledge.get` with `answer(body)`: an answer's fields, or a Response. */
function stubGet(answer: (body: Body) => object) {
  const fetchMock = vi.fn(async (_url: string, init?: RequestInit) => {
    const out = answer(JSON.parse(String(init?.body ?? "{}")) as Body);
    return out instanceof Response ? out : json(out);
  });
  vi.stubGlobal("fetch", fetchMock);
  return fetchMock;
}

/** The body of each `knowledge.get`, without the `consumer` every dashboard call carries. */
const linkReads = (fetchMock: ReturnType<typeof stubGet>) =>
  fetchMock.mock.calls
    .filter(([url]) => String(url).endsWith("/v1/knowledge.get"))
    .map(([, init]) => {
      const { consumer: _, ...body } = JSON.parse(String(init?.body)) as Body;
      return body;
    });

const answer = (graph: LinkGraph, over: object = {}) => ({ found: true, source_uri: URI, graph, applied: [], ...over });

/** The strong graph to a read without leads, the graph with the lead to one with them. */
const byAuthority = (body: Body) => answer(body.links?.authority === "all" ? WITH_LEAD : STRONG);

const openLinks = () => userEvent.click(screen.getByRole("button", { name: /^Links/ }));

/** Each row's name and edge words, in the order shown. */
const rows = (root: HTMLElement = document.body) =>
  within(root)
    .queryAllByRole("listitem")
    .map((li) => li.textContent ?? "");

describe("LinksPanel", () => {
  beforeEach(() => localStorage.clear());
  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
  });

  it("reads no links until it is opened, then the default view with `links: {}` and one line of text", async () => {
    const fetchMock = stubGet(byAuthority);
    render(<LinksPanel place={PLACE} sourceUri={URI} />);
    expect(linkReads(fetchMock)).toEqual([]);
    await openLinks();
    await screen.findByText("Batch price lookups");
    expect(linkReads(fetchMock)).toEqual([
      { org: "acme", namespace: "team", source_uri: URI, links: {}, lines: { start: 1, end: 1 } },
    ]);
  });

  it("shows the strong links by default and the leads on request, as the fetch answers them", async () => {
    const fetchMock = stubGet(byAuthority);
    const onOpen = vi.fn();
    render(<LinksPanel place={PLACE} sourceUri={URI} onOpen={onOpen} />);
    await openLinks();
    await screen.findByText("Batch price lookups");
    expect(rows()).toHaveLength(2);
    expect(screen.queryByText("Standup notes")).toBeNull();

    await userEvent.click(screen.getByRole("checkbox", { name: "Show leads" }));
    await screen.findByText("Standup notes");
    expect(linkReads(fetchMock).at(-1)?.links).toEqual({ authority: "all" });
    expect(rows()).toHaveLength(3);
    const lead = screen.getAllByRole("listitem").find((li) => li.textContent?.includes("Standup notes"));
    expect(within(lead as HTMLElement).getByText("Lead")).toBeInTheDocument();
    // The rows name the nodes and relations the fetch answered, no more and no fewer.
    const shown = rows().join("\n");
    for (const n of WITH_LEAD.nodes.slice(1)) expect(shown).toContain(n.title);
    expect(new Set(WITH_LEAD.edges.map((e) => e.relation))).toEqual(
      new Set(rows().map((r) => /(fixed_by|references|mentions) · /.exec(r)?.[1])),
    );

    await userEvent.click(screen.getByRole("button", { name: "Cart spec" }));
    expect(onOpen).toHaveBeenCalledWith("specs/cart.md", "team");
  });

  it("at two steps lists each node and link of the fetch's answer once, under its hop, with no axe violation", async () => {
    const fetchMock = stubGet((body) => (body.links?.depth === 2 ? depth2 : answer(graphOf([], []))));
    const place = { org: "acme", namespace: "pub" };
    const { container } = render(<LinksPanel place={place} sourceUri={URI} />);
    await openLinks();
    await screen.findByText("No strong links.");
    await userEvent.click(screen.getByRole("radio", { name: "2 steps" }));
    const direct = await screen.findByRole("region", { name: "Directly linked" });
    expect(linkReads(fetchMock).at(-1)?.links).toEqual({ depth: 2 });
    const twoSteps = screen.getByRole("region", { name: "Two steps away" });
    expect(rows(direct)).toEqual([
      "Batch cart price lookupsfixed_by · incoming",
      "Raise the checkout timeoutfixed_by · incoming",
    ]);
    expect(rows(twoSteps)).toEqual([
      "Batch cart price lookups for release 2.2backported_as · incoming",
      "Batch cart price lookups for release 2.3backported_as · incoming",
    ]);
    expect(rows()).toHaveLength(depth2.graph.edges.length);
    await userEvent.click(screen.getByRole("checkbox", { name: "Show leads" }));
    await screen.findByRole("region", { name: "Directly linked" });
    expect(linkReads(fetchMock).at(-1)?.links).toEqual({ depth: 2, authority: "all" });
    expect(await axeViolations(container)).toEqual([]);
  });

  it("shows a node's cut at a limit and reads on with its `next` as given; a hub is not expanded", async () => {
    const more = { op: "knowledge.get", arguments: { namespace: "team", source_uri: URI, links: { cursor: "c1" } } };
    const hubNext = {
      op: "knowledge.get",
      arguments: { namespace: "team", source_uri: "big.md", links: { depth: 1 } },
    };
    const first = graphOf(
      [
        node("big.md", "Release index", {
          hub: true,
          degree: 300,
          degree_bounded: true,
          truncated: true,
          cut: { reason: "hub", next: hubNext },
        }),
      ],
      [edge("big.md", "references")],
      { truncated: true },
    );
    first.nodes[0] = { ...SEED, truncated: true, cut: { reason: "limit", remaining: 3, next: more } };
    const page = graphOf([node("specs/cart.md", "Cart spec")], [edge("specs/cart.md", "references")]);
    const clamp = { field: "links.depth", requested: 2, served: 1, setting: "knowledge_links_traverse_max_hops" };
    const fetchMock = stubGet((body) => (body.links?.cursor ? answer(page) : answer(first, { applied: [clamp] })));
    render(<LinksPanel place={PLACE} sourceUri={URI} />);
    await openLinks();
    expect(await screen.findByText("3 more links")).toBeInTheDocument();
    expect(screen.getByText("Hub: 300+ links, not expanded")).toBeInTheDocument();
    expect(screen.getByText("Depth limited to 1 by this server.")).toBeInTheDocument();
    // One Show more: the hub's cut has none.
    await userEvent.click(screen.getByRole("button", { name: "Show more" }));
    await screen.findByText("Cart spec");
    expect(linkReads(fetchMock).at(-1)).toEqual({ ...more.arguments, org: "acme", lines: { start: 1, end: 1 } });
    expect(rows()).toHaveLength(2);
    expect(screen.queryByText("3 more links")).toBeNull();
    expect(screen.queryByRole("button", { name: "Show more" })).toBeNull();
    expect(linkReads(fetchMock).some((b) => b.source_uri === "big.md")).toBe(false);
  });

  it("reads on past the node cap from the graph's `next`", async () => {
    const more = {
      op: "knowledge.get",
      arguments: { namespace: "team", source_uri: URI, links: { cursor: "n1" }, fields: ["source_uri", "graph"] },
    };
    const first = graphOf([node("a.md", "Alpha")], [edge("a.md", "references")], {
      truncated: true,
      cut: { reason: "nodes", next: more },
    });
    const page = graphOf([node("b.md", "Beta")], [edge("b.md", "references")]);
    const fetchMock = stubGet((body) => answer(body.links?.cursor ? page : first));
    render(<LinksPanel place={PLACE} sourceUri={URI} />);
    await openLinks();
    await screen.findByText("Stopped at the node limit.");
    await userEvent.click(screen.getByRole("button", { name: "Show more" }));
    await screen.findByText("Beta");
    expect(linkReads(fetchMock).at(-1)).toEqual({ ...more.arguments, org: "acme", lines: { start: 1, end: 1 } });
    expect(rows()).toEqual(["Alphareferences · outgoing", "Betareferences · outgoing"]);
    expect(screen.queryByText("Stopped at the node limit.")).toBeNull();
  });

  it("filters by relation, still offering the relations the unfiltered read served", async () => {
    const fetchMock = stubGet((body) => {
      const only = (body.links?.relations as string[] | undefined) ?? [];
      return answer(only.length ? { ...STRONG, edges: STRONG.edges.filter((e) => only.includes(e.relation)) } : STRONG);
    });
    render(<LinksPanel place={PLACE} sourceUri={URI} />);
    await openLinks();
    await screen.findByText("Cart spec");
    await userEvent.click(screen.getByRole("checkbox", { name: "fixed_by" }));
    expect(linkReads(fetchMock).at(-1)?.links).toEqual({ relations: ["fixed_by"] });
    await vi.waitFor(() => expect(rows()).toHaveLength(1));
    expect(screen.getByRole("checkbox", { name: "references" })).not.toBeChecked();
    await userEvent.click(screen.getByRole("button", { name: "All relations" }));
    expect(linkReads(fetchMock).at(-1)?.links).toEqual({});
    await vi.waitFor(() => expect(rows()).toHaveLength(2));
  });

  it("reads the direction picked", async () => {
    const fetchMock = stubGet(byAuthority);
    render(<LinksPanel place={PLACE} sourceUri={URI} />);
    await openLinks();
    await screen.findByText("Cart spec");
    await userEvent.click(screen.getByRole("button", { name: /^Direction/ }));
    // Click UI's Select items carry no option role; they are addressed by value.
    const outgoing = await vi.waitFor(() => {
      const item = document.querySelector<HTMLElement>('[cui-select-item][data-value="out"]');
      expect(item).not.toBeNull();
      return item as HTMLElement;
    });
    await userEvent.click(outgoing);
    await vi.waitFor(() => expect(linkReads(fetchMock).at(-1)?.links).toEqual({ direction: "out" }));
  });

  it("says a server that ignores `links` does not support them, never that there are none", async () => {
    stubGet(() => ({ found: true, source_uri: URI, ignored_args: ["links"] }));
    render(<LinksPanel place={PLACE} sourceUri={URI} />);
    await openLinks();
    expect(await screen.findByText("This server does not support links; nothing was listed.")).toBeInTheDocument();
    expect(screen.queryByText("No strong links.")).toBeNull();
    expect(screen.queryByRole("checkbox", { name: "Show leads" })).toBeNull();
  });

  it("says a document out of reach is not available, and names no linked document", async () => {
    stubGet(() => json({ detail: { code: "NOT_FOUND", message: "No such document." } }, 404));
    render(<LinksPanel place={PLACE} sourceUri={URI} />);
    await openLinks();
    expect(await screen.findByText("This document is not available.")).toBeInTheDocument();
    expect(rows()).toEqual([]);
    expect(screen.queryByRole("checkbox", { name: "Show leads" })).toBeNull();
  });

  it("offers a retry after a failed read", async () => {
    let calls = 0;
    stubGet(() => (calls++ === 0 ? json({ detail: { code: "INTERNAL", message: "boom" } }, 500) : answer(STRONG)));
    render(<LinksPanel place={PLACE} sourceUri={URI} />);
    await openLinks();
    await userEvent.click(await screen.findByRole("button", { name: "Retry" }));
    expect(await screen.findByText("Cart spec")).toBeInTheDocument();
  });

  it("shows every role that reads the document the same section and controls", async () => {
    stubGet(byAuthority);
    await renderAsRoles(
      () => <LinksPanel place={PLACE} sourceUri={URI} />,
      ["viewer", "writer", "admin"],
      async (_role, view) => {
        await openLinks();
        await view.findByText("Cart spec");
        expect(view.getByRole("radio", { name: "2 steps" })).toBeInTheDocument();
        expect(view.getByRole("checkbox", { name: "Show leads" })).toBeInTheDocument();
        expect(rows()).toHaveLength(2);
        localStorage.clear();
      },
    );
  });
});
