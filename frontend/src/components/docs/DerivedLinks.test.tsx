import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { DerivedEdge, LinkNode } from "../../api/knowledge";
import { axeViolations } from "../../test/axe";
import { cleanup, render, screen, within } from "../../test/rtl";
import { DerivedLinks } from "./DerivedLinks";

const DOC = "issues/1.md";

const node = (address: string, title: string, over: Partial<LinkNode> = {}): LinkNode => ({
  address,
  title,
  kind: "document",
  namespace: "team",
  state: "live",
  hop: 1,
  ...over,
});

const derived = (to: string, via: string[], projected?: Record<string, string[]>): DerivedEdge => ({
  from: DOC,
  to,
  relation: "fix_lines",
  direction: "out",
  authority: "strong",
  basis: "inferred",
  asserters: [],
  attributes: {},
  validity: {},
  hop: via.length + 1,
  derived: true,
  via,
  ...(projected ? { projected } : {}),
});

const NODES = [
  node(DOC, "Checkout times out", { hop: 0 }),
  node("changes/10.md", "Batch price lookups"),
  node("changes/11.md", "Batch price lookups for release 1", { hop: 2 }),
];
// The fix, then its backport through the fix: each with its target branch. The backport's
// path passes a lead, so the server serves it as one.
const FIX = derived("changes/10.md", [], { target_branch: ["main"] });
const BACKPORT: DerivedEdge = {
  ...derived("changes/11.md", ["changes/10.md"], { target_branch: ["release-1", "release-1.1"] }),
  authority: "lead",
};

const rows = () =>
  within(screen.getByRole("region", { name: "Derived" }))
    .queryAllByRole("listitem")
    .map((li) => li.textContent);

describe("DerivedLinks", () => {
  afterEach(cleanup);

  it("lists each derived link in the answer's order: rule, linked item, the items passed and the rule's facet values", async () => {
    const onOpen = vi.fn();
    const { container } = render(
      <DerivedLinks
        state={{ kind: "read", edges: [FIX, BACKPORT], nodes: NODES, warnings: [], filtered: false }}
        pageNs="team"
        onOpen={onOpen}
      />,
    );
    expect(rows()).toEqual([
      "fix_lines→Batch price lookupstarget_branch: main",
      "fix_lines→Batch price lookups for release 1via Batch price lookupstarget_branch: release-1, release-1.1",
    ]);
    // Computed, not asserted: no authority badge, and nothing to confirm.
    const region = screen.getByRole("region", { name: "Derived" });
    expect(within(region).queryByText("Lead")).toBeNull();
    expect(
      within(region)
        .getAllByRole("button")
        .map((b) => b.textContent),
    ).toEqual(["Batch price lookups", "Batch price lookups for release 1"]);
    await userEvent.click(screen.getByRole("button", { name: "Batch price lookups for release 1" }));
    expect(onOpen).toHaveBeenCalledWith("changes/11.md", "team");
    expect(await axeViolations(container)).toEqual([]);
  });

  it("names an item the graph does not list by its address, opens no entity or deleted item, and shows no empty facet", () => {
    const entity = node("entity:service/billing", "", { namespace: "", kind: "service" });
    const gone = node("changes/12.md", "Dropped change", { state: "gone" });
    const edges = [
      derived("entity:service/billing", ["changes/9.md"], { target_branch: [] }),
      derived("changes/12.md", []),
    ];
    render(
      <DerivedLinks
        state={{ kind: "read", edges, nodes: [entity, gone], warnings: [], filtered: false }}
        pageNs="team"
        onOpen={vi.fn()}
      />,
    );
    expect(rows()).toEqual(["fix_lines→entity:service/billingvia changes/9.md", "fix_lines→Dropped change"]);
    expect(screen.queryByRole("button")).toBeNull();
  });

  it("words a retired relation's warning and shows a reason it has no words for by its code", () => {
    const warnings = [
      { rule: "fix_lines", reason: "relation_retired", relation: "backport" },
      { rule: "fix_scope", reason: "a_later_reason", relation: "" },
    ];
    render(<DerivedLinks state={{ kind: "read", edges: [], nodes: NODES, warnings, filtered: false }} pageNs="team" />);
    expect(screen.getByText("fix_lines answers nothing: its relation backport was retired.")).toBeInTheDocument();
    const other = screen.getByText("a_later_reason");
    expect(other.tagName).toBe("CODE");
    expect(other.parentElement).toHaveTextContent("fix_scope answered fewer links than it could: a_later_reason");
    expect(screen.queryByText("No derived links.")).toBeNull();
  });

  it("says when a read found no derived link", () => {
    render(
      <DerivedLinks state={{ kind: "read", edges: [], nodes: NODES, warnings: [], filtered: false }} pageNs="team" />,
    );
    expect(screen.getByText("No derived links.")).toBeInTheDocument();
  });

  it("says a read with a relation filter that found none applied only the rules the filter names", () => {
    render(
      <DerivedLinks state={{ kind: "read", edges: [], nodes: NODES, warnings: [], filtered: true }} pageNs="team" />,
    );
    expect(
      screen.getByText(
        "Derived links come only from the rules the Relations filter names. Clear it to apply every rule.",
      ),
    ).toBeInTheDocument();
    expect(screen.queryByText("No derived links.")).toBeNull();
  });

  it("says a server that did not compute them did not apply them, never that there are none", () => {
    render(<DerivedLinks state={{ kind: "not_applied" }} pageNs="team" />);
    expect(screen.getByRole("status")).toHaveTextContent(
      "Not applied by this server: derived links. Try again after the upgrade.",
    );
    const text = document.body.textContent ?? "";
    expect(text).not.toContain("links.derived");
    expect(text).not.toContain("{then}");
    expect(screen.queryByText("No derived links.")).toBeNull();
    expect(screen.queryByRole("listitem")).toBeNull();
  });

  it("draws fifty derived links at a time", async () => {
    const many = Array.from({ length: 60 }, (_, i) => derived(`changes/${100 + i}.md`, []));
    render(
      <DerivedLinks state={{ kind: "read", edges: many, nodes: NODES, warnings: [], filtered: false }} pageNs="team" />,
    );
    expect(rows()).toHaveLength(50);
    await userEvent.click(screen.getByRole("button", { name: "Show 10 more" }));
    expect(rows()).toHaveLength(60);
  });

  it("draws a row for each link to one address that two namespaces hold, naming the address and opening neither, and gives a page's first row the focus", async () => {
    const errors = vi.spyOn(console, "error").mockImplementation(() => {});
    const first = Array.from({ length: 50 }, (_, i) => derived(`changes/${100 + i}.md`, []));
    // Past the first fifty: the rule reaching the first row's address in a second namespace,
    // then another item. A link names its end by address alone.
    const edges = [...first, derived("changes/100.md", []), derived("changes/200.md", [])];
    const nodes = [
      ...NODES,
      node("changes/100.md", "Retry the checkout"),
      node("changes/100.md", "Retry the payment", { namespace: "ops" }),
      node("changes/200.md", "Cache the cart"),
    ];
    render(
      <DerivedLinks
        state={{ kind: "read", edges, nodes, warnings: [], filtered: false }}
        pageNs="team"
        onOpen={vi.fn()}
      />,
    );
    await userEvent.click(screen.getByRole("button", { name: "Show 2 more" }));
    const items = within(screen.getByRole("region", { name: "Derived" })).getAllByRole("listitem");
    expect(items).toHaveLength(52);
    expect(new Set(items.map((li) => li.getAttribute("data-derived"))).size).toBe(52);
    expect(items[50]).toHaveFocus();
    for (const li of [items[0], items[50]]) {
      expect(li).toHaveTextContent(/^fix_lines→changes\/100\.md$/);
      expect(within(li).queryByRole("button")).toBeNull();
    }
    expect(within(items[51]).getByRole("button", { name: "Cache the cart" })).toBeInTheDocument();
    expect(errors.mock.calls.flat().join(" ")).not.toMatch(/same key/);
    errors.mockRestore();
  });
});
