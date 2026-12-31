import { cleanup, render, screen, within } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { ChainEdge, ChainNode, ChainRow, MemoryChain } from "../api/chain";
import { ApiError } from "../lib/errors";
import { axeViolations } from "../test/axe";
import { WhyPanel } from "./WhyPanel";

const readChain = vi.hoisted(() => vi.fn());
vi.mock("../api/chain", () => ({ readChain }));

const scope = { org: "acme", namespace: "team" };
const SEED = "hyp:ledger-latency";

const row = (agent: string, over: Partial<ChainRow> = {}): ChainRow => ({
  memory_id: `id-${agent}`,
  agent,
  user_id: "-",
  session_id: "-",
  memory_type: "semantic",
  label: "",
  excerpt: "",
  written_by: "",
  written_at: null,
  state_by: "",
  state_at: null,
  assessments: [],
  ...over,
});
const node = (memory_key: string, hop: number, rows = [row(`writer-of-${memory_key}`)]): ChainNode => ({
  memory_key,
  hop,
  direction: hop ? "why" : "seed",
  rows,
});
const edge = (from_key: string, to_key: string, relation: string, sentence: string): ChainEdge => ({
  from_key,
  to_key,
  relation,
  author: "alice",
  at: "2026-12-14T10:00:00Z",
  sentence,
});
const REFUTES =
  'exp:latency-run (experiment, done) refutes hyp:ledger-latency (hypothesis, refuted): "p99 rose to 80 ms with FINAL" (14 Dec, alice).';
const RESTS_ON = "hyp:ledger-latency (hypothesis, refuted) rests on dec:ledger (decision, decided) (12 Dec, alice).";
const DEEPER = "dec:ledger (decision, decided) rests on req:audit (requirement) (10 Dec, bob).";
const chain = (over: Partial<MemoryChain> = {}): MemoryChain => ({
  seed: SEED,
  seed_decision: null,
  nodes: [
    node(SEED, 0),
    node("dec:ledger", 1),
    node("exp:latency-run", 1, [row("bench", { user_id: "alice", session_id: "s1" }), row("older")]),
    node("req:audit", 2),
  ],
  edges: [
    edge("exp:latency-run", SEED, "refutes", REFUTES),
    edge(SEED, "dec:ledger", "depends_on", RESTS_ON),
    edge("dec:ledger", "req:audit", "depends_on", DEEPER),
  ],
  suggested: [],
  not_shown: 0,
  cut: false,
  ...over,
});
const nothing = (over: Partial<MemoryChain> = {}) => chain({ nodes: [node(SEED, 0)], edges: [], ...over });

function show(onOpen = vi.fn()) {
  return render(<WhyPanel scope={scope} memoryKey={SEED} onOpen={onOpen} />);
}

describe("WhyPanel", () => {
  beforeEach(() => {
    readChain.mockResolvedValue(chain());
  });
  afterEach(() => {
    cleanup();
    readChain.mockReset();
  });

  it("prints each edge's sentence in the answer's order, with no suggested section", async () => {
    show();
    await screen.findByText(REFUTES);
    expect(readChain).toHaveBeenCalledTimes(1);
    expect(readChain).toHaveBeenCalledWith(scope, SEED, expect.objectContaining({ direction: "why", depth: 3 }));
    const items = within(screen.getByRole("list")).getAllByRole("listitem");
    expect(items.map((li) => li.firstElementChild?.textContent)).toEqual([REFUTES, RESTS_ON, DEEPER]);
    expect(screen.queryByRole("heading", { name: "Suggested (not accepted)" })).toBeNull();
    expect(screen.queryByText(/do(es)? not exist/)).toBeNull();
    expect(screen.queryByText(/longer chain/)).toBeNull();
  });

  it("lists suggestions under their own heading, never as an edge", async () => {
    const said = "hyp:ledger-latency rests on dec:sharding (suggested, said by the assistant)";
    readChain.mockResolvedValue(
      chain({
        suggested: [
          {
            suggestion_id: "s1",
            what: "link",
            from_key: SEED,
            to_key: "dec:sharding",
            relation: "depends_on",
            suggested_kind: "",
            said_by: "the assistant",
            sentence: said,
          },
        ],
      }),
    );
    show();
    const heading = await screen.findByRole("heading", { level: 4, name: "Suggested (not accepted)" });
    const list = heading.parentElement?.parentElement?.querySelector("ul");
    expect(list).toHaveTextContent(said);
    expect(within(list as HTMLElement).queryByRole("button")).toBeNull();
    expect(screen.getAllByRole("button", { name: /^Open / })).toHaveLength(3);
  });

  it("counts the linked rows the caller cannot read or that do not exist, singular and plural", async () => {
    readChain.mockResolvedValue(chain({ not_shown: 1 }));
    show();
    expect(await screen.findByText("1 linked row you cannot read or that does not exist")).toBeVisible();
    cleanup();
    readChain.mockResolvedValue(chain({ not_shown: 1200 }));
    show();
    expect(
      await screen.findByText(`${(1200).toLocaleString()} linked rows you cannot read or that do not exist`),
    ).toBeVisible();
  });

  it("says when nothing links, in each mode, and when only rows it cannot show do", async () => {
    readChain.mockResolvedValue(nothing());
    show();
    expect(await screen.findByText("Nothing this rests on yet.")).toBeVisible();
    await userEvent.click(screen.getByRole("button", { name: "Show what rests on it" }));
    expect(await screen.findByText("Nothing rests on this yet.")).toBeVisible();
    cleanup();
    readChain.mockResolvedValue(nothing({ not_shown: 3 }));
    show();
    expect(
      await screen.findByText("The only links lead to rows you cannot read or that do not exist (3)."),
    ).toBeVisible();
    expect(screen.queryByText(/^3 linked rows/)).toBeNull();
  });

  it("says the chain was cut", async () => {
    readChain.mockResolvedValue(chain({ cut: true }));
    show();
    expect(await screen.findByText("Showing part of a longer chain; open a row to follow it further.")).toBeVisible();
  });

  it("says a failed read, and Retry reads again with the focus on the heading", async () => {
    readChain.mockRejectedValueOnce(new ApiError({ status: 404, code: "UNKNOWN_OP", message: "unknown operation" }));
    show();
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent(/^The chain could not be read\. .*unknown operation/);
    await userEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(screen.getByRole("heading", { level: 3, name: "Why" })).toHaveFocus();
    expect(await screen.findByText(REFUTES)).toBeVisible();
    expect(readChain).toHaveBeenCalledTimes(2);
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("says a memory with no live row has no chain, with no Retry", async () => {
    readChain.mockRejectedValue(
      new ApiError({ status: 404, code: "NOT_FOUND", message: `no live row under '${SEED}'` }),
    );
    show();
    expect(await screen.findByText("This memory has no live row, so it has no chain.")).toBeVisible();
    expect(screen.queryByRole("alert")).toBeNull();
    expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
    cleanup();
    // A route the server does not serve answers 404 with no code: a failure, not an empty chain.
    readChain.mockRejectedValue(new ApiError({ status: 404, message: "Not Found" }));
    show();
    expect(await screen.findByRole("alert")).toHaveTextContent(/^The chain could not be read\./);
    expect(screen.getByRole("button", { name: "Retry" })).toBeVisible();
  });

  it("opens the newest row of the edge's far end, never the seed", async () => {
    const onOpen = vi.fn();
    show(onOpen);
    await screen.findByText(REFUTES);
    const opens = screen.getAllByRole("button", { name: /^Open / });
    expect(opens.map((b) => b.getAttribute("aria-label"))).toEqual([
      "Open exp:latency-run",
      "Open dec:ledger",
      "Open req:audit",
    ]);
    await userEvent.click(opens[0]);
    expect(onOpen).toHaveBeenCalledWith({
      key: "exp:latency-run",
      memory_id: "id-bench",
      agent: "bench",
      user_id: "alice",
      session_id: "s1",
    });
    await userEvent.click(opens[2]);
    expect(onOpen).toHaveBeenLastCalledWith({
      key: "req:audit",
      memory_id: "id-writer-of-req:audit",
      agent: "writer-of-req:audit",
      user_id: "-",
      session_id: "-",
    });
  });

  it("tells a decision of another scope and a version from the row of the same key, and opens neither", async () => {
    const DECISION = "decision:queue";
    const REVISES =
      "decision:queue (decision, decided) revises decision:queue in company (decision, decided) (14 Dec).";
    const REPLACES =
      "decision:queue as said 3 Dec (decision) replaces decision:queue as said 1 Dec (decision) (14 Dec).";
    const RESTS_ON_NOTE = "decision:queue (decision, decided) rests on note:queue (note) (12 Dec, alice).";
    readChain.mockResolvedValue(
      chain({
        seed: DECISION,
        nodes: [
          node(DECISION, 0),
          node("note:queue", 1),
          { ...node(DECISION, 1), namespace: "company" },
          { ...node(DECISION, 1), version_id: "v3" },
          { ...node(DECISION, 2), version_id: "v1" },
        ],
        edges: [
          { ...edge(DECISION, DECISION, "revises", REVISES), author: "", to_namespace: "company" },
          { ...edge(DECISION, DECISION, "supersedes", REPLACES), author: "", from_version: "v3", to_version: "v1" },
          edge(DECISION, "note:queue", "depends_on", RESTS_ON_NOTE),
        ],
      }),
    );
    render(<WhyPanel scope={scope} memoryKey={DECISION} onOpen={vi.fn()} />);
    await screen.findByText(REVISES);
    const items = within(screen.getByRole("list")).getAllByRole("listitem");
    expect(items.map((li) => li.firstElementChild?.textContent)).toEqual([REVISES, REPLACES, RESTS_ON_NOTE]);
    expect(screen.getAllByRole("button", { name: /^Open / }).map((b) => b.getAttribute("aria-label"))).toEqual([
      "Open note:queue",
    ]);
  });

  it("toggles to what rests on the row, a pressed button with one label", async () => {
    const { container } = show();
    await screen.findByText(REFUTES);
    expect(await axeViolations(container)).toEqual([]);
    const toggle = screen.getByRole("button", { name: "Show what rests on it" });
    expect(toggle).toHaveAttribute("aria-pressed", "false");
    readChain.mockResolvedValue(chain({ edges: [edge("req:audit", SEED, "depends_on", "req:audit rests on it.")] }));
    await userEvent.click(toggle);
    expect(toggle).toHaveAttribute("aria-pressed", "true");
    expect(toggle).toHaveFocus();
    expect(screen.getByRole("heading", { level: 3, name: "What rests on it" })).toBeVisible();
    expect(await screen.findByText("req:audit rests on it.")).toBeVisible();
    expect(readChain).toHaveBeenLastCalledWith(scope, SEED, expect.objectContaining({ direction: "impact" }));
    expect(await axeViolations(container)).toEqual([]);
    await userEvent.click(toggle);
    expect(readChain).toHaveBeenLastCalledWith(scope, SEED, expect.objectContaining({ direction: "why" }));
    expect(screen.getByRole("heading", { level: 3, name: "Why" })).toBeVisible();
  });
});
