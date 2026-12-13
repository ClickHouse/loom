import { act, cleanup, fireEvent, render, screen, waitFor } from "../test/rtl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { CodeContextPackRow, CodeDiagram } from "../api";
import { ApiError } from "../lib/errors";
import { axeViolations } from "../test/axe";
import { PacksTab } from "./Code";

// An expanded PR pack draws the PR's change diagram beside the pack, and a PR number with no
// pack (an open PR) offers to draw one.

const listCodeContextPacks = vi.fn();
const codeContextPack = vi.fn();
const codeDiagram = vi.fn();
vi.mock("../api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../api")>();
  return {
    ...actual,
    listCodeContextPacks: (...a: unknown[]) => listCodeContextPacks(...a),
    codeContextPack: (...a: unknown[]) => codeContextPack(...a),
    codeDiagram: (...a: unknown[]) => codeDiagram(...a),
  };
});

const ID = { org: "dev", namespace: "code-acme" };

const pack = (pr: number): CodeContextPackRow => ({
  pr_number: pr,
  merge_commit_sha: "abcdef1234",
  pack_tokens: 1200,
  created_at: "2026-09-20 07:00:00",
  title: `PR ${pr}`,
  author: "dev",
  merged_at: "2026-09-20 07:00:00",
});

const diagram = (mermaid: string): CodeDiagram => ({
  summary: "Drew the change.",
  as_of: "abcdef1234567890",
  tier: "scip",
  epistemic: "exact",
  causes: [],
  mermaid,
  nodes: 2,
  edges: 1,
  truncated: false,
  omitted_nodes: 0,
  omitted_edges: 0,
  node_index: [],
  unplaced: [],
  cached: false,
  trace_run_id: "",
});

function deferred<T>() {
  let resolve: (v: T) => void = () => {};
  const promise = new Promise<T>((r) => (resolve = r));
  return { promise, resolve };
}

const openRow = (pr: number) => fireEvent.click(screen.getByText(`PR ${pr}`).closest("button") as HTMLElement);

beforeEach(() => {
  listCodeContextPacks.mockReset();
  codeContextPack.mockReset();
  codeDiagram.mockReset();
  localStorage.clear();
});
afterEach(cleanup);

describe("PR packs change diagram", () => {
  it("reads the pack and the diagram together, and shows the change diagram", async () => {
    listCodeContextPacks.mockResolvedValue({ rows: [pack(7)], total: 1 });
    const packRead = deferred<unknown>();
    const diagramRead = deferred<CodeDiagram>();
    codeContextPack.mockReturnValue(packRead.promise);
    codeDiagram.mockReturnValue(diagramRead.promise);
    const { container } = render(<PacksTab id={ID} repo="acme/app" />);
    await screen.findByText("PR 7");
    openRow(7);
    await waitFor(() => expect(codeDiagram).toHaveBeenCalledTimes(1));
    expect(codeContextPack).toHaveBeenCalledTimes(1);
    expect(codeDiagram.mock.calls[0].slice(0, 2)).toEqual([ID, { kind: "change", pr_number: 7 }]);
    await act(async () => {
      packRead.resolve({ context: "the pack", tokens_used: 30, source: "pack" });
      diagramRead.resolve(diagram("flowchart LR\n  n1 --> n2"));
    });
    expect(await screen.findByRole("heading", { name: "Change diagram" })).toBeInTheDocument();
    expect(screen.getByText("the pack")).toBeInTheDocument();
    expect(screen.getByLabelText("Change diagram as Mermaid")).toHaveTextContent("n1 --> n2");
    expect(await axeViolations(container)).toEqual([]);
  });

  it("says a failed drawing failed, and Try again reads it again", async () => {
    listCodeContextPacks.mockResolvedValue({ rows: [pack(7)], total: 1 });
    codeContextPack.mockResolvedValue({ context: "the pack", tokens_used: 30, source: "pack" });
    codeDiagram.mockRejectedValueOnce(
      new ApiError({ status: 422, code: "VALIDATION_FAILED", message: "the diff is too large" }),
    );
    codeDiagram.mockResolvedValueOnce(diagram("flowchart LR"));
    render(<PacksTab id={ID} repo="acme/app" />);
    await screen.findByText("PR 7");
    openRow(7);
    expect(await screen.findByText(/^Couldn't draw the change diagram: .*the diff is too large/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Try again" }));
    expect(await screen.findByRole("heading", { name: "Change diagram" })).toBeInTheDocument();
    expect(codeDiagram).toHaveBeenCalledTimes(2);
    expect(screen.queryByText(/Couldn't draw the change diagram/)).toBeNull();
  });

  it("shows nothing when the server draws no diagrams yet", async () => {
    listCodeContextPacks.mockResolvedValue({ rows: [pack(7)], total: 1 });
    codeContextPack.mockResolvedValue({ context: "the pack", tokens_used: 30, source: "pack" });
    codeDiagram.mockRejectedValue(new ApiError({ status: 404 }));
    render(<PacksTab id={ID} repo="acme/app" />);
    await screen.findByText("PR 7");
    openRow(7);
    expect(await screen.findByText("the pack")).toBeInTheDocument();
    await waitFor(() => expect(codeDiagram).toHaveBeenCalledTimes(1));
    await act(async () => {});
    expect(screen.queryByText(/change diagram/i)).toBeNull();
    expect(screen.queryByRole("button", { name: "Try again" })).toBeNull();
  });

  it("offers the diagram of a PR with no pack, reads it only on a click, and says the server's words", async () => {
    listCodeContextPacks.mockResolvedValue({ rows: [], total: 0 });
    codeDiagram.mockRejectedValueOnce(
      new ApiError({ status: 404, code: "RESOURCE_NOT_FOUND", message: "no open or merged PR #123 in this index" }),
    );
    codeDiagram.mockResolvedValueOnce(diagram("flowchart LR\n  open --> pr"));
    render(<PacksTab id={ID} repo="acme/app" />);
    await screen.findByText("Packs appear as merges are ingested.");
    fireEvent.change(screen.getByLabelText("Filter by PR number"), { target: { value: "123" } });
    const draw = await screen.findByRole("button", { name: "Draw the change diagram of PR #123" });
    expect(codeDiagram).not.toHaveBeenCalled();
    fireEvent.click(draw);
    // A PR the index does not hold is the server's refusal, not a server without diagrams.
    expect(await screen.findByText(/no open or merged PR #123 in this index/)).toBeInTheDocument();
    expect(codeDiagram.mock.calls[0].slice(0, 2)).toEqual([ID, { kind: "change", pr_number: 123 }]);
    fireEvent.click(screen.getByRole("button", { name: "Try again" }));
    expect(await screen.findByLabelText("Change diagram as Mermaid")).toHaveTextContent("open --> pr");
  });

  it("drops a late diagram of a row that was closed while another opened", async () => {
    listCodeContextPacks.mockResolvedValue({ rows: [pack(3), pack(2)], total: 2 });
    codeContextPack.mockResolvedValue({ context: "the pack", tokens_used: 30, source: "pack" });
    const first = deferred<CodeDiagram>();
    const second = deferred<CodeDiagram>();
    codeDiagram.mockReturnValueOnce(first.promise).mockReturnValueOnce(second.promise);
    render(<PacksTab id={ID} repo="acme/app" />);
    await screen.findByText("PR 3");
    openRow(3);
    await waitFor(() => expect(codeDiagram).toHaveBeenCalledTimes(1));
    openRow(3);
    openRow(2);
    await waitFor(() => expect(codeDiagram).toHaveBeenCalledTimes(2));
    expect(codeDiagram.mock.calls[1][1]).toEqual({ kind: "change", pr_number: 2 });
    await act(async () => first.resolve(diagram("flowchart LR\n  late --> three")));
    expect(screen.queryByText(/late --> three/)).toBeNull();
    await act(async () => second.resolve(diagram("flowchart LR\n  pr --> two")));
    expect(await screen.findByLabelText("Change diagram as Mermaid")).toHaveTextContent("pr --> two");
    expect(screen.queryByText(/late --> three/)).toBeNull();
  });
});
