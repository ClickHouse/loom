import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { DerivedEdge, LinkEdge, LinkGraph, LinkNode } from "../../api/knowledge";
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

/** Picks `value` in Direction. Click UI's Select items carry no option role; they are
 *  addressed by value. */
async function pickDirection(value: "out" | "in") {
  await userEvent.click(screen.getByRole("button", { name: /^Direction/ }));
  const item = await vi.waitFor(() => {
    const found = document.querySelector<HTMLElement>(`[cui-select-item][data-value="${value}"]`);
    expect(found).not.toBeNull();
    return found as HTMLElement;
  });
  await userEvent.click(item);
}

/** The row that names `name`. */
const rowOf = (name: string) =>
  screen.getAllByRole("listitem").find((li) => li.textContent?.startsWith(name)) as HTMLElement;

describe("LinksPanel", () => {
  beforeEach(() => localStorage.clear());
  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
  });

  it("reads no links until it is opened, then the default view with `links: {}` and the graph alone", async () => {
    const fetchMock = stubGet(byAuthority);
    render(<LinksPanel place={PLACE} sourceUri={URI} />);
    expect(linkReads(fetchMock)).toEqual([]);
    await openLinks();
    await screen.findByText("Batch price lookups");
    expect(linkReads(fetchMock)).toEqual([
      { include_per_item: true, org: "acme", namespace: "team", source_uri: URI, links: {}, fields: ["source_uri"] },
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

  it("shows a node's cut at a limit and reads on with its `next` as given, the focus going to the row it added; a hub is not expanded", async () => {
    const more = {
      op: "knowledge.get",
      arguments: { namespace: "team", source_uri: URI, links: { cursor: "c1" }, fields: ["source_uri"] },
    };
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
    first.nodes[0] = { ...SEED, truncated: true, cut: { reason: "limit", next: more } };
    const page = graphOf([node("specs/cart.md", "Cart spec")], [edge("specs/cart.md", "references")]);
    const clamp = { field: "links.depth", requested: 2, served: 1, setting: "knowledge_links_traverse_max_hops" };
    const fetchMock = stubGet((body) => (body.links?.cursor ? answer(page) : answer(first, { applied: [clamp] })));
    render(<LinksPanel place={PLACE} sourceUri={URI} onOpen={vi.fn()} />);
    await openLinks();
    expect(await screen.findByText("More links")).toBeInTheDocument();
    expect(screen.getByText("Hub: 300+ links, not expanded")).toBeInTheDocument();
    expect(screen.getByText("Depth limited to 1 by this server.")).toBeInTheDocument();
    // One Show more, described by its cut: the hub's cut has none.
    const showMore = screen.getByRole("button", { name: "Show more" });
    expect(showMore).toHaveAccessibleDescription("More links");
    await userEvent.click(showMore);
    await screen.findByText("Cart spec");
    expect(linkReads(fetchMock).at(-1)).toEqual({ ...more.arguments, include_per_item: true, org: "acme" });
    expect(rows()).toHaveLength(2);
    expect(screen.queryByText("More links")).toBeNull();
    expect(screen.queryByRole("button", { name: "Show more" })).toBeNull();
    // The page cleared the cut and its Show more, which held the focus: the row it added takes it.
    expect(screen.getByRole("button", { name: "Cart spec" })).toHaveFocus();
    expect(linkReads(fetchMock).some((b) => b.source_uri === "big.md")).toBe(false);
  });

  it("describes each node's Show more by the node and its cut", async () => {
    const next = { op: "knowledge.get", arguments: { namespace: "team", source_uri: "a.md", links: { cursor: "a1" } } };
    const cut = { reason: "limit" as const, next };
    const graph = graphOf(
      [node("a.md", "Alpha", { truncated: true, cut }), node("b.md", "Beta", { truncated: true, cut })],
      [edge("a.md", "references"), edge("b.md", "references")],
    );
    stubGet(() => answer(graph));
    render(<LinksPanel place={PLACE} sourceUri={URI} />);
    await openLinks();
    await screen.findByText("Alpha");
    expect(screen.getAllByRole("button", { name: "Show more" })).toHaveLength(2);
    for (const name of ["Alpha", "Beta"])
      expect(within(rowOf(name)).getByRole("button", { name: "Show more" })).toHaveAccessibleDescription(
        `${name} More links`,
      );
  });

  it("reads on past the node cap from the graph's `next`, the focus on Show more until its cut is gone", async () => {
    const call = (cursor: string) => ({
      op: "knowledge.get",
      arguments: { namespace: "team", source_uri: URI, links: { cursor }, fields: ["source_uri"] },
    });
    const capped = (next: string) => ({ truncated: true, cut: { reason: "nodes" as const, next: call(next) } });
    const first = graphOf([node("a.md", "Alpha")], [edge("a.md", "references")], capped("n1"));
    const pages: Record<string, LinkGraph> = {
      n1: graphOf([node("b.md", "Beta")], [edge("b.md", "references")], capped("n2")),
      n2: graphOf([node("c.md", "Gamma")], [edge("c.md", "references")]),
    };
    const fetchMock = stubGet((body) => answer(pages[String(body.links?.cursor)] ?? first));
    render(<LinksPanel place={PLACE} sourceUri={URI} />);
    await openLinks();
    await screen.findByText("Stopped at the node limit.");
    const showMore = screen.getByRole("button", { name: "Show more" });
    expect(showMore).toHaveAccessibleDescription("Stopped at the node limit.");
    await userEvent.click(showMore);
    await screen.findByText("Beta");
    expect(linkReads(fetchMock).at(-1)).toEqual({ ...call("n1").arguments, include_per_item: true, org: "acme" });
    // The page left a cut: its Show more stays, and keeps the focus.
    expect(showMore).toHaveFocus();
    await userEvent.click(showMore);
    await screen.findByText("Gamma");
    expect(rows()).toEqual(["Alphareferences · outgoing", "Betareferences · outgoing", "Gammareferences · outgoing"]);
    expect(screen.queryByText("Stopped at the node limit.")).toBeNull();
    expect(rowOf("Gamma")).toHaveFocus();
  });

  it("draws a long hop fifty links at a time", async () => {
    const many = Array.from({ length: 60 }, (_, i) => `n${String(i).padStart(2, "0")}.md`);
    stubGet(() =>
      answer(
        graphOf(
          many.map((a) => node(a, a)),
          many.map((a) => edge(a, "references")),
        ),
      ),
    );
    render(<LinksPanel place={PLACE} sourceUri={URI} />);
    await openLinks();
    const more = await screen.findByRole("button", { name: "Show 10 more" });
    expect(rows()).toHaveLength(50);
    await userEvent.click(more);
    expect(rows()).toHaveLength(60);
    expect(screen.queryByRole("button", { name: /^Show \d+ more$/ })).toBeNull();
    expect(rowOf("n50.md")).toHaveFocus();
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

  it("takes back a relation the namespace refuses as a filter, and says why beside the relations", async () => {
    const refusal = {
      code: "VALIDATION_FAILED",
      reason: "relation_unknown",
      field: "links.relations",
      message: "links.relations: relation backported_as is not registered here. Registered: fixed_by, references.",
    };
    // A link asserted in another namespace, under a relation only that namespace registers.
    const graph = graphOf(
      [...STRONG.nodes.slice(1), node("changes/9.md", "Older backport", { namespace: "ops" })],
      [...STRONG.edges, edge("changes/9.md", "backported_as")],
    );
    const fetchMock = stubGet((body) => {
      const only = (body.links?.relations as string[] | undefined) ?? [];
      if (only.includes("backported_as")) return json({ detail: refusal }, 422);
      return answer(only.length ? { ...graph, edges: graph.edges.filter((e) => only.includes(e.relation)) } : graph);
    });
    render(<LinksPanel place={PLACE} sourceUri={URI} />);
    await openLinks();
    await screen.findByText("Older backport");
    await userEvent.click(screen.getByRole("checkbox", { name: "fixed_by" }));
    await vi.waitFor(() => expect(rows()).toHaveLength(1));
    await userEvent.click(screen.getByRole("checkbox", { name: "backported_as" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("relation backported_as is not registered here");
    // The filter goes back to the relations last served, whose list stayed: no read again.
    expect(rows()).toEqual(["Batch price lookupsfixed_by · incoming"]);
    await vi.waitFor(() => expect(rowOf("Batch price lookups").closest("[aria-busy]")).toBeNull());
    expect(linkReads(fetchMock).map((b) => b.links)).toEqual([
      {},
      { relations: ["fixed_by"] },
      { relations: ["fixed_by", "backported_as"] },
    ]);
    expect(screen.getByRole("checkbox", { name: "fixed_by" })).toBeChecked();
    expect(screen.getByRole("checkbox", { name: "backported_as" })).not.toBeChecked();
    // The next change of the controls clears the words.
    await userEvent.click(screen.getByRole("button", { name: "All relations" }));
    await vi.waitFor(() => expect(rows()).toHaveLength(3));
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("keeps the links listed, marked busy, while a change of the controls is read", async () => {
    let release = () => {};
    const held = new Promise<void>((resolve) => {
      release = resolve;
    });
    vi.stubGlobal(
      "fetch",
      vi.fn(async (_url: string, init?: RequestInit) => {
        const body = JSON.parse(String(init?.body ?? "{}")) as Body;
        if (body.links?.authority === "all") await held;
        return json(byAuthority(body));
      }),
    );
    render(<LinksPanel place={PLACE} sourceUri={URI} />);
    await openLinks();
    await screen.findByText("Cart spec");
    await userEvent.click(screen.getByRole("checkbox", { name: "Show leads" }));
    await vi.waitFor(() => expect(rowOf("Cart spec").closest("[aria-busy]")).not.toBeNull());
    expect(rows()).toHaveLength(2);
    release();
    expect(await screen.findByText("Standup notes")).toBeInTheDocument();
    expect(rowOf("Cart spec").closest("[aria-busy]")).toBeNull();
  });

  it("reads the direction picked", async () => {
    const fetchMock = stubGet(byAuthority);
    render(<LinksPanel place={PLACE} sourceUri={URI} />);
    await openLinks();
    await screen.findByText("Cart spec");
    await pickDirection("out");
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
        expect(view.getByRole("checkbox", { name: "Include derived" })).toBeInTheDocument();
        expect(rows()).toHaveLength(2);
        localStorage.clear();
      },
    );
  });
  describe("Include derived", () => {
    const derived = (to: string, via: string[], branches: string[]): DerivedEdge => ({
      ...edge(to, "fix_lines", { basis: "inferred", asserters: [], hop: via.length + 1 }),
      derived: true,
      via,
      projected: { target_branch: branches },
    });
    const FIX = derived("changes/7.md", [], ["main"]);
    // Its path passes a lead, so a read with the leads is served it as one.
    const BACKPORT: DerivedEdge = { ...derived("changes/8.md", ["changes/7.md"], ["release-2.3"]), authority: "lead" };
    // Two stored links and two derived ones, which a read asking for them adds.
    const WITH_DERIVED: LinkGraph = {
      ...STRONG,
      nodes: [...STRONG.nodes, node("changes/8.md", "Batch price lookups for release 2.3", { hop: 2 })],
      edges: [...STRONG.edges, FIX, BACKPORT],
      derived_warnings: [],
    };
    const byDerived = (body: Body) => answer(body.links?.derived === true ? WITH_DERIVED : STRONG);
    const includeDerived = () => userEvent.click(screen.getByRole("checkbox", { name: "Include derived" }));
    const derivedRegion = () => screen.findByRole("region", { name: "Derived" });

    it("is off by default and sends no `derived`; turned on, it reads again with `derived: true` and the other options unchanged", async () => {
      const fetchMock = stubGet(byDerived);
      render(<LinksPanel place={PLACE} sourceUri={URI} />);
      await openLinks();
      await screen.findByText("Cart spec");
      expect(screen.getByRole("checkbox", { name: "Include derived" })).not.toBeChecked();
      expect(screen.getByRole("checkbox", { name: "Include derived" })).toHaveAccessibleDescription(
        "Links computed at read from this namespace's rules. Nothing is stored.",
      );
      expect(linkReads(fetchMock).at(-1)?.links).toEqual({});
      expect(screen.queryByRole("region", { name: "Derived" })).toBeNull();
      await userEvent.click(screen.getByRole("checkbox", { name: "Show leads" }));
      await includeDerived();
      await derivedRegion();
      expect(linkReads(fetchMock).at(-1)?.links).toEqual({ authority: "all", derived: true });
      await includeDerived();
      await vi.waitFor(() => expect(screen.queryByRole("region", { name: "Derived" })).toBeNull());
      expect(linkReads(fetchMock).at(-1)?.links).toEqual({ authority: "all" });
    });

    it("lists the stored links once, and the derived ones apart, field for field as the fetch answers them", async () => {
      stubGet(byDerived);
      const { container } = render(<LinksPanel place={PLACE} sourceUri={URI} onOpen={vi.fn()} />);
      await openLinks();
      await screen.findByText("Cart spec");
      await userEvent.click(screen.getByRole("checkbox", { name: "Show leads" }));
      await includeDerived();
      const region = await derivedRegion();
      expect(rows(region)).toEqual([
        "fix_lines→Batch price lookupstarget_branch: main",
        "fix_lines→Batch price lookups for release 2.3via Batch price lookupstarget_branch: release-2.3",
      ]);
      // Computed, not asserted: a derived lead carries no Lead badge.
      expect(within(region).queryByText("Lead")).toBeNull();
      const stored = rows().filter((r) => !rows(region).includes(r));
      expect(stored).toEqual(["Batch price lookupsfixed_by · incoming", "Cart specreferences · outgoing"]);
      // The relations offered are those of the stored links: a rule's name is not one.
      expect(screen.queryByRole("checkbox", { name: "fix_lines" })).toBeNull();
      expect(await axeViolations(container)).toEqual([]);
    });

    it.each([
      ["the stored link it added", [node("specs/pay.md", "Payment spec")], "Payment spec"],
      ["the last stored link shown when it adds none the reader can read", [], "Cart spec"],
    ])(
      "keeps the first read's derived links while a cut's page merges, the focus going to %s",
      async (_, added: LinkNode[], focused) => {
        const next = {
          op: "knowledge.get",
          arguments: { namespace: "team", source_uri: URI, links: { cursor: "n1" }, fields: ["source_uri", "graph"] },
        };
        const first = { ...WITH_DERIVED, truncated: true, cut: { reason: "nodes" as const, next } };
        // A page carries no derived link: the server derives them on a read's first page.
        const page = graphOf(
          added,
          added.map((n) => edge(n.address, "references")),
          { derived_warnings: [] },
        );
        stubGet((body) => (body.links?.cursor ? answer(page) : answer(body.links?.derived ? first : STRONG)));
        render(<LinksPanel place={PLACE} sourceUri={URI} onOpen={vi.fn()} />);
        await openLinks();
        await screen.findByText("Cart spec");
        await includeDerived();
        const derivedRows = rows(await derivedRegion());
        expect(derivedRows).toHaveLength(2);
        await userEvent.click(screen.getByRole("button", { name: "Show more" }));
        await vi.waitFor(() => expect(screen.queryByText("Stopped at the node limit.")).toBeNull());
        // The hops list stored links alone, and the first read's derived links stay as they were.
        expect(rows()).toEqual([
          "Batch price lookupsfixed_by · incoming",
          "Cart specreferences · outgoing",
          ...added.map((n) => `${n.title}references · outgoing`),
          ...derivedRows,
        ]);
        expect(rows(screen.getByRole("region", { name: "Derived" }))).toEqual(derivedRows);
        // The page removed the Show more that held the focus: a stored row takes it, never a derived one.
        expect(screen.getByRole("button", { name: focused })).toHaveFocus();
        expect(document.activeElement?.closest("li")).toHaveAttribute("data-link");
      },
    );

    it.each([
      ["the strong links", false, "No strong stored links."],
      ["the leads too", true, "No stored links."],
    ])(
      "reading %s in a direction no stored link takes, says there are no stored links beside the derived ones",
      async (_, leads, line) => {
        // A rule follows the direction each step of its path names: Direction narrows the stored links alone.
        const fetchMock = stubGet((body) =>
          body.links?.direction === "in" ? answer({ ...WITH_DERIVED, edges: [FIX, BACKPORT] }) : byDerived(body),
        );
        render(<LinksPanel place={PLACE} sourceUri={URI} />);
        await openLinks();
        await screen.findByText("Cart spec");
        if (leads) await userEvent.click(screen.getByRole("checkbox", { name: "Show leads" }));
        await includeDerived();
        await derivedRegion();
        await pickDirection("in");
        expect(await screen.findByText(line)).toBeInTheDocument();
        expect(screen.queryByText(leads ? "No links." : "No strong links.")).toBeNull();
        expect(rows(screen.getByRole("region", { name: "Derived" }))).toHaveLength(2);
        expect(linkReads(fetchMock).at(-1)?.links).toMatchObject({ direction: "in", derived: true });
      },
    );

    it("says a relation filter chose the rules when a filtered read finds no derived link, never that there are none", async () => {
      // As the server answers: a filter naming only stored relations applies no rule.
      const fetchMock = stubGet((body) =>
        body.links?.relations ? answer({ ...STRONG, derived_warnings: [] }) : byDerived(body),
      );
      render(<LinksPanel place={PLACE} sourceUri={URI} />);
      await openLinks();
      await screen.findByText("Cart spec");
      await includeDerived();
      await screen.findByText("Batch price lookups for release 2.3");
      await userEvent.click(screen.getByRole("checkbox", { name: "fixed_by" }));
      const line = await screen.findByText(
        "Derived links come only from the rules the Relations filter names. Clear it to apply every rule.",
      );
      const region = screen.getByRole("region", { name: "Derived" });
      expect(region).toContainElement(line);
      expect(region.textContent).not.toContain("No derived links.");
      expect(linkReads(fetchMock).at(-1)?.links).toEqual({ relations: ["fixed_by"], derived: true });
    });

    it("words a rule's warning beside the derived links", async () => {
      const warnings = [
        { rule: "fix_lines", reason: "relation_retired", relation: "backport" },
        { rule: "fix_scope", reason: "a_later_reason", relation: "" },
      ];
      stubGet((body) => answer(body.links?.derived ? { ...STRONG, derived_warnings: warnings } : STRONG));
      render(<LinksPanel place={PLACE} sourceUri={URI} />);
      await openLinks();
      await screen.findByText("Cart spec");
      await includeDerived();
      const region = await derivedRegion();
      expect(
        within(region).getByText("fix_lines answers nothing: its relation backport was retired."),
      ).toBeInTheDocument();
      expect(within(region).getByText("a_later_reason").parentElement).toHaveTextContent(
        "fix_scope answered fewer links than it could: a_later_reason",
      );
      expect(within(region).queryByText("No derived links.")).toBeNull();
    });

    it.each([
      ["names `links.derived` as ignored", { ignored_args: ["links.derived"] }],
      ["has no warnings list", {}],
    ])("says derived links were not applied when the answer %s, and still lists the stored links", async (_, over) => {
      stubGet((body) => answer(STRONG, body.links?.derived ? over : {}));
      render(<LinksPanel place={PLACE} sourceUri={URI} />);
      await openLinks();
      await screen.findByText("Cart spec");
      await includeDerived();
      const region = await derivedRegion();
      expect(within(region).getByRole("status")).toHaveTextContent(
        "Not applied by this server: derived links. Try again after the upgrade.",
      );
      expect(region.textContent).not.toMatch(/links\.derived|\{then\}|No derived links\./);
      expect(rows()).toHaveLength(2);
    });
  });
});
