import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { type FacetExplain, getKnowledge, type KnowledgeDocument } from "../../api/knowledge";
import { ApiError } from "../../lib/errors";
import { axeViolations } from "../../test/axe";
import { cleanup, render, screen, waitFor, within } from "../../test/rtl";
import { PropertiesPanel } from "./PropertiesPanel";

vi.mock("../../api/knowledge", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api/knowledge")>()),
  getKnowledge: vi.fn(),
}));

const PLACE = { org: "acme", namespace: "eng" };
const URI = "https://tracker.example.com/acme/41";
const FACETS = { component: ["A"], severity: ["high"] };
const EXPLAIN: FacetExplain[] = [
  {
    field: "component",
    value: "A",
    type: "keyword",
    rule_id: "component",
    input: "text",
    span: [10, 11],
    excerpt: "A",
  },
  { field: "severity", value: "high", type: "enum", rule_id: "sev", input: "metadata.labels", entry: 2 },
];

const open = () => userEvent.click(screen.getByRole("button", { name: /^Properties/ }));
const explain = () => screen.getByRole("button", { name: "Explain" });

function answer(over: Partial<KnowledgeDocument> = {}): KnowledgeDocument {
  return { found: true, source_uri: URI, facets: FACETS, facet_explain: EXPLAIN, ...over } as KnowledgeDocument;
}

function panel(facets: Record<string, string[]> | null = FACETS) {
  return render(<PropertiesPanel properties={null} facets={facets} place={PLACE} sourceUri={URI} />);
}

describe("PropertiesPanel", () => {
  beforeEach(() => {
    localStorage.clear();
    vi.mocked(getKnowledge).mockReset();
  });
  afterEach(cleanup);

  it("lists each property with its value, with no axe violation", async () => {
    const { container } = render(
      <PropertiesPanel properties={{ status: "accepted", owner: "dana" }} place={PLACE} sourceUri={URI} />,
    );
    await open();
    expect(screen.getByRole("rowheader", { name: "status" })).toBeInTheDocument();
    expect(screen.getByRole("cell", { name: "accepted" })).toBeInTheDocument();
    expect(screen.getByRole("cell", { name: "dana" })).toBeInTheDocument();
    expect(screen.queryByRole("table", { name: "Facets" })).toBeNull();
    expect(await axeViolations(container)).toEqual([]);
  });

  it("shows no panel for a document without properties or facets, nor for a server that serves none", () => {
    const { container, rerender } = render(<PropertiesPanel properties={{}} place={PLACE} sourceUri={URI} />);
    expect(container).toBeEmptyDOMElement();
    rerender(<PropertiesPanel properties={null} facets={{}} place={PLACE} sourceUri={URI} />);
    expect(container).toBeEmptyDOMElement();
    rerender(<PropertiesPanel properties={undefined} facets={null} place={PLACE} sourceUri={URI} />);
    expect(container).toBeEmptyDOMElement();
  });

  it("shows a synced document's facets without a property table", async () => {
    const { container } = panel();
    await open();
    const table = screen.getByRole("table", { name: "Facets" });
    expect(within(table).getByRole("rowheader", { name: "component" })).toBeInTheDocument();
    expect(within(table).getByRole("cell", { name: "high" })).toBeInTheDocument();
    expect(screen.getAllByRole("table")).toHaveLength(1);
    expect(getKnowledge).not.toHaveBeenCalled();
    expect(await axeViolations(container)).toEqual([]);
  });

  it("explains each value once per document, keeping the answer while off", async () => {
    let answered: (a: KnowledgeDocument) => void = () => undefined;
    vi.mocked(getKnowledge).mockReturnValue(new Promise((resolve) => (answered = resolve)));
    const { container } = panel();
    await open();
    expect(explain()).toHaveAttribute("aria-pressed", "false");
    await userEvent.click(explain());
    expect(explain()).toHaveAttribute("aria-pressed", "true");
    expect(await screen.findByText("Reading where each value came from…")).toBeInTheDocument();
    answered(answer());
    expect(await screen.findByText("component · text")).toBeInTheDocument();
    expect(screen.queryByText("Reading where each value came from…")).toBeNull();
    expect(screen.getByText("sev · metadata.labels")).toBeInTheDocument();
    expect(screen.getByText("map entry 2")).toBeInTheDocument();
    expect(container.querySelector("q")?.textContent).toBe("A");
    expect(getKnowledge).toHaveBeenCalledTimes(1);
    expect(vi.mocked(getKnowledge).mock.calls[0]?.slice(0, 2)).toEqual([PLACE, URI]);
    expect(vi.mocked(getKnowledge).mock.calls[0]?.[2]).toMatchObject({ explain: "facets" });
    expect(await axeViolations(container)).toEqual([]);
    await userEvent.click(explain());
    expect(screen.queryByText("component · text")).toBeNull();
    await userEvent.click(explain());
    expect(screen.getByText("component · text")).toBeInTheDocument();
    expect(getKnowledge).toHaveBeenCalledTimes(1);
  });

  it("shows a refused explain with its request id and retries it", async () => {
    vi.mocked(getKnowledge)
      .mockRejectedValueOnce(new ApiError({ status: 503, message: "Store unavailable", requestId: "req-42" }))
      .mockResolvedValueOnce(answer());
    panel();
    await open();
    await userEvent.click(explain());
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("req-42");
    await userEvent.click(within(alert).getByRole("button", { name: "Retry" }));
    expect(await screen.findByText("component · text")).toBeInTheDocument();
    expect(getKnowledge).toHaveBeenCalledTimes(2);
  });

  it("says when the server does not explain facets, and turns the toggle off", async () => {
    vi.mocked(getKnowledge).mockResolvedValue(answer({ facet_explain: undefined, ignored_args: ["explain"] }));
    panel();
    await open();
    await userEvent.click(explain());
    expect(await screen.findByText("This server does not explain facets yet.")).toBeInTheDocument();
    await waitFor(() => expect(explain()).toHaveAttribute("aria-pressed", "false"));
  });

  it("reaches the toggle by Tab, with no axe violation at phone width", async () => {
    window.innerWidth = 375;
    const { container } = panel();
    await open();
    await userEvent.tab();
    expect(explain()).toHaveFocus();
    expect(await axeViolations(container)).toEqual([]);
    window.innerWidth = 1024;
  });
});
