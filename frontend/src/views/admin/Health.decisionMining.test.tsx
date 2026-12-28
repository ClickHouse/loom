import userEvent from "@testing-library/user-event";
import { act, cleanup, fireEvent, render, screen, within } from "../../test/rtl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("../../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api")>()),
  listCostRollup: vi.fn(),
}));
import { listCostRollup, type CostRow } from "../../api";
import { useStore } from "../../lib/state";
import { axeViolations } from "../../test/axe";
import { EMPTY_NAMESPACE_HEALTH } from "../../test/namespaceHealth";
import { Health } from "./Health";
import { DecisionMiningSpendPanel } from "./DecisionMiningSpend";

// Health's Decision mining spend section: what each source's decision mining cost today and
// over the last 7 days, in UTC, read from the ledger for the org, with an All sources row;
// its loading, error and empty states; and who sees it.

// The panel's clock: its UTC day is TODAY.
const NOW = new Date("2026-03-02T23:30:00Z");
const TODAY = "2026-03-02";
const EARLIER = "2026-02-27";
const SUPPORT = "00000000-0000-4000-8000-0000000000a1";
const DESIGN = "00000000-0000-4000-8000-0000000000a2";
const GONE = "00000000-0000-4000-8000-0000000000a3";

const row = (source: string, source_name: string, day: string, cost_usd: number, ops: number): CostRow => ({
  day,
  agent: null,
  namespace: null,
  user_id: null,
  model: null,
  source,
  source_name,
  operation: "worker.decision_mining",
  ops,
  errors: 0,
  tokens: 0,
  embed_tokens: 0,
  cost_usd,
  latency_p50_ms: 0,
  latency_p95_ms: 0,
  latency_p99_ms: 0,
});

const answer = (rows: CostRow[]) => ({ rows, total_ops: rows.reduce((n, r) => n + r.ops, 0) });

/** The table's body rows, each as its cells' text: the table repeats its heading inside each
 *  cell for a narrow screen. */
async function tableRows() {
  const table = await screen.findByRole("table", { name: "Decision mining spend" });
  const headings = within(table)
    .getAllByRole("columnheader")
    .map((th) => th.textContent ?? "");
  return within(table)
    .getAllByRole("row")
    .slice(1)
    .map((r) =>
      within(r)
        .getAllByRole("cell")
        .map((c, i) => (c.textContent ?? "").slice(headings[i].length)),
    );
}

const as = (roles: string[]) =>
  useStore.setState({
    identity: { org: "acme", namespace: "team", agent: "loom-ui" },
    whoami: { authenticated: true, subject: "o@example.com", org: "acme", roles },
  });

describe("The decision mining spend panel", () => {
  beforeEach(() => {
    vi.useFakeTimers({ toFake: ["Date"] });
    vi.setSystemTime(NOW);
    as(["ORG_ADMIN"]);
  });
  afterEach(() => {
    cleanup();
    vi.useRealTimers();
    vi.clearAllMocks();
    useStore.setState({ whoami: null, identity: null });
  });

  // Fails when a source's day outside today counts as today, when a removed source loses
  // its row, or when the All sources row does not sum every source.
  it("lists each source's spend today and over the week, the org's first", async () => {
    vi.mocked(listCostRollup).mockResolvedValue(
      answer([
        row(SUPPORT, "support", TODAY, 1.25, 3),
        row(SUPPORT, "support", EARLIER, 2, 4),
        row(DESIGN, "design", EARLIER, 0.5, 1),
        row(GONE, "", TODAY, 4, 2),
      ]),
    );
    const { container } = render(<DecisionMiningSpendPanel />);
    const table = await screen.findByRole("table", { name: "Decision mining spend" });
    expect(
      within(table)
        .getAllByRole("columnheader")
        .map((h) => h.textContent),
    ).toEqual(["Source", "Today (UTC)", "Last 7 days (UTC)", "Document runs"]);
    expect(await tableRows()).toEqual([
      ["All sources", "$5.25", "$7.75", "10"],
      ["Removed source", "$4.00", "$4.00", "2"],
      ["support", "$1.25", "$3.25", "7"],
      ["design", "$0.00", "$0.50", "1"],
    ]);
    // One org-wide read of the worker's rows, by source and day, over 7 days.
    expect(vi.mocked(listCostRollup).mock.calls).toEqual([
      [
        { org: "acme", namespace: "team" },
        expect.objectContaining({
          orgWide: true,
          days: 7,
          operation: "worker.decision_mining",
          groupBy: ["source", "day"],
        }),
      ],
    ]);
    expect(await axeViolations(container)).toEqual([]);
  });

  it("shows a skeleton while the read runs", () => {
    vi.mocked(listCostRollup).mockReturnValue(new Promise(() => {}));
    render(<DecisionMiningSpendPanel />);
    expect(screen.getByRole("status", { name: "Loading decision mining spend" })).toBeInTheDocument();
    expect(screen.queryByRole("table")).toBeNull();
  });

  // Fails when a failed read reads as no spend, or when Retry does not read again.
  it("says a failed read failed, and Retry reads again", async () => {
    vi.mocked(listCostRollup)
      .mockRejectedValueOnce(new Error("cost.summary unavailable"))
      .mockResolvedValueOnce(answer([row(SUPPORT, "support", TODAY, 1, 1)]));
    render(<DecisionMiningSpendPanel />);
    expect(await screen.findByText("Couldn't load decision mining spend")).toBeInTheDocument();
    expect(screen.queryByText("No decision mining spend in the last 7 days.")).toBeNull();
    await userEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(await tableRows()).toEqual([
      ["All sources", "$1.00", "$1.00", "1"],
      ["support", "$1.00", "$1.00", "1"],
    ]);
    expect(listCostRollup).toHaveBeenCalledTimes(2);
  });

  it("says when no source spent anything in the last 7 days", async () => {
    vi.mocked(listCostRollup).mockResolvedValue(answer([]));
    render(<DecisionMiningSpendPanel />);
    expect(await screen.findByText("No decision mining spend in the last 7 days.")).toBeInTheDocument();
    expect(screen.queryByRole("table")).toBeNull();
  });
});

describe("Health's decision mining spend section", () => {
  const heading = () => screen.queryByRole("heading", { name: "Decision mining spend", level: 2 });
  beforeEach(() => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => ({ ok: true, json: async () => ({ rows: [], workers: {}, ...EMPTY_NAMESPACE_HEALTH }) })),
    );
    vi.mocked(listCostRollup).mockResolvedValue(answer([]));
  });
  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
    vi.clearAllMocks();
    window.history.replaceState(null, "", "/");
    useStore.setState({ whoami: null, identity: null, myNamespaces: null });
  });

  it("waits for the section to open before reading the org's spend", async () => {
    as(["ORG_ADMIN"]);
    render(<Health />);
    const toggle = screen.getByRole("button", { name: "Decision mining spend" });
    expect(toggle).toHaveAttribute("aria-expanded", "false");
    // useAbortableEffect schedules the initial read in a microtask.
    await act(async () => {});
    expect(listCostRollup).not.toHaveBeenCalled();
    await userEvent.click(toggle);
    expect(toggle).toHaveAttribute("aria-expanded", "true");
    expect(await screen.findByText("No decision mining spend in the last 7 days.")).toBeVisible();
    expect(listCostRollup).toHaveBeenCalledTimes(1);
  });

  it("?tab=mining_spend opens Is it working scrolled to the section", async () => {
    as(["ORG_ADMIN"]);
    window.history.replaceState(null, "", "/admin/health?tab=mining_spend");
    const scrolled = vi.spyOn(Element.prototype, "scrollIntoView");
    render(<Health />);
    expect(screen.getByRole("tab", { name: "Is it working" })).toHaveAttribute("aria-selected", "true");
    expect(scrolled.mock.contexts).toEqual([screen.getByRole("region", { name: "Decision mining spend" })]);
    expect(screen.getByText(/A source that spends its daily budget queues the rest for the next day/)).toBeVisible();
    expect(screen.getByText(/mining options to raise its budget or narrow what it mines/)).toBeVisible();
    expect(screen.getByText(/Uploaded files use the deployment's daily budget/)).toBeVisible();
    expect(screen.getByText(/raise it or turn off Mine uploads for the namespace/)).toBeVisible();
    expect(await screen.findByText("No decision mining spend in the last 7 days.")).toBeVisible();
    expect(listCostRollup).toHaveBeenCalledTimes(1);
  });

  // Fails when the org's spend shows to, or is read for, a role without the org admin claim.
  it.each([["ADMIN"], ["VIEWER"]])("is hidden from %s and reads nothing", async (role) => {
    as([role]);
    useStore.setState({ myNamespaces: [] });
    render(<Health />);
    fireEvent.mouseDown(screen.getByRole("tab", { name: "Is it working" }));
    expect(screen.getByRole("heading", { name: "Repairs", level: 2 })).toBeInTheDocument();
    await new Promise((r) => setTimeout(r, 20));
    expect(heading()).toBeNull();
    expect(listCostRollup).not.toHaveBeenCalled();
  });
});
