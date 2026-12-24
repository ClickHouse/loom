import { act, cleanup, fireEvent, render, screen, within } from "../test/rtl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { CodeEdge, CodeUnit } from "../api";
import { useStore } from "../lib/state";
import { axeViolations } from "../test/axe";
import { ExploreTab } from "./Code";

// An opened symbol says what can call it: its callers, the tables, events and lists that hold
// it, the server's note when it has no edge to show, and a read that failed as failed.

const api = vi.hoisted(() => ({
  codeSearch: vi.fn(),
  codeSymbol: vi.fn(),
  codeCallers: vi.fn(),
  codeCallees: vi.fn(),
}));
const docs = vi.hoisted(() => ({ knowledgeCovering: vi.fn() }));
vi.mock("../api", async (importOriginal) => ({ ...(await importOriginal<typeof import("../api")>()), ...api }));
vi.mock("../api/knowledgeCovering", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api/knowledgeCovering")>()),
  ...docs,
}));

const unit: CodeUnit = {
  unit_id: "u-1",
  path: "src/server.c",
  start_line: 3,
  end_line: 9,
  symbol: "getCommand",
  kind: "function",
  signature: "",
  body: "",
  elided: false,
  description: "",
  tier: "",
  score: 0,
  churn: 0,
  amp: 0,
  tested: false,
};

const none = { edges: [], seed_symbols: ["getCommand"], truncated: false };
const caller: CodeEdge = {
  edge_kind: "calls",
  from_symbol: "processCommand",
  to_symbol: "getCommand",
  from_symbol_id: "s-2",
  to_symbol_id: "s-1",
  path: "src/server.c",
};
const inTable = {
  text: "registered in `commandTable` (field `proc` of `struct command`) at `src/server.c:210`",
  role: "table",
  key: "command.proc",
  container: "commandTable",
  path: "src/server.c",
  line: 210,
};
const inList = { ...inTable, text: "added to the list `handlers` at `src/server.c:300`", role: "list_add", line: 300 };

async function open() {
  const view = render(<ExploreTab id={{ org: "dev", namespace: "code-acme" }} />);
  fireEvent.change(screen.getByLabelText("Search code"), { target: { value: "getCommand" } });
  await act(async () => {
    fireEvent.click(screen.getByRole("button", { name: "Search" }));
  });
  await act(async () => {
    fireEvent.click(screen.getByRole("button", { name: "getCommand" }));
  });
  return view;
}

beforeEach(() => {
  useStore.setState({ identity: { org: "dev", namespace: "team", agent: "dashboard" } });
  api.codeSearch.mockResolvedValue({
    results: [unit],
    route: "hybrid",
    abstain: false,
    abstain_reason: "",
    retrieval_risk: "low",
    retrieval_confidence: 0.9,
    tokens_returned: 10,
  });
  api.codeSymbol.mockResolvedValue({ definitions: [unit], ambiguous: false });
  api.codeCallers.mockResolvedValue(none);
  api.codeCallees.mockResolvedValue({
    ...none,
    edges: [{ ...caller, from_symbol: "getCommand", to_symbol: "lookup" }],
  });
  docs.knowledgeCovering.mockResolvedValue({
    repo: "",
    code_namespace: "code-acme",
    rows: [],
    total: 0,
    checked: { state: "checked", reason: "", note: "" },
  });
});
afterEach(() => {
  cleanup();
  vi.clearAllMocks();
  useStore.setState({ identity: null });
});

describe("Explore's callers", () => {
  it("lists where a function without a caller is registered", async () => {
    api.codeCallers.mockResolvedValue({
      ...none,
      note: "No direct call is indexed.",
      registrations: [inTable, inList],
      registrations_more: 3,
    });
    const { container } = await open();
    const list = screen.getByRole("list", { name: "Can be called indirectly" });
    expect(
      within(list)
        .getAllByRole("listitem")
        .map((li) => li.textContent),
    ).toEqual([inTable.text, inList.text]);
    expect(screen.getByText("and 3 more")).toBeInTheDocument();
    expect(screen.getByText("no direct call in the graph")).toBeInTheDocument();
    expect(screen.queryByText("none in the graph")).toBeNull();
    expect(await axeViolations(container)).toEqual([]);
  });

  it("lists the registrations of a function with callers under them", async () => {
    api.codeCallers.mockResolvedValue({ ...none, edges: [caller], registrations: [inTable] });
    await open();
    expect(screen.getByRole("button", { name: "processCommand" })).toBeInTheDocument();
    expect(screen.getByRole("list", { name: "Can be called indirectly" })).toHaveTextContent(inTable.text);
    expect(screen.queryByText("no direct call in the graph")).toBeNull();
    expect(screen.queryByText(/^and \d+ more$/)).toBeNull();
  });

  it("shows the server's note for a name it does not walk", async () => {
    const note = "7 definitions share this name: open one of them";
    api.codeCallers.mockResolvedValue({ ...none, note });
    await open();
    expect(screen.getByText(note)).toBeInTheDocument();
    expect(screen.queryByText("none in the graph")).toBeNull();
  });

  it("says which list could not be read and keeps the other and the definition", async () => {
    api.codeCallers.mockRejectedValue(new Error("timeout"));
    await open();
    expect(screen.getByText("Callers").parentElement).toHaveTextContent(/^Callerscould not be read$/);
    expect(screen.queryByText("none in the graph")).toBeNull();
    expect(screen.getByRole("button", { name: "lookup" })).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: "Docs covering getCommand" })).toBeInTheDocument();
  });

  it("says none in the graph when the server sends neither note nor registrations", async () => {
    await open();
    expect(screen.getByText("none in the graph")).toBeInTheDocument();
    expect(screen.queryByText("Can be called indirectly")).toBeNull();
  });
});
