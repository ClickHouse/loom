import userEvent from "@testing-library/user-event";
import { cleanup, fireEvent, render, screen, within } from "../../test/rtl";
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
import { DecisionRederiveSpendPanel } from "./DecisionRederiveSpend";
import { utcDay } from "../../lib/format";

// Health's Decision mining spend section: what each source's decision mining cost today and
// over the last 7 days, in UTC, read from the ledger for the org, with an All sources row;
// its loading, error and empty states; and who sees it. Then its Re-derivation after
// removals section: what stating decisions again from their remaining sources cost after
// each privacy removal, by source and removal.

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
async function tableRows(name = "Decision mining spend") {
  const table = await screen.findByRole("table", { name });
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

  // Fails when a page load reads the org's ledger for a section nobody opened, or when
  // opening a section again reads it again.
  it.each([
    ["Decision mining spend", "No decision mining spend in the last 7 days."],
    ["Re-derivation after removals", "No re-derivation spend in the last 7 days."],
  ])("%s reads the ledger once, when it is opened", async (title, empty) => {
    as(["ORG_ADMIN"]);
    render(<Health />);
    const toggle = screen.getByRole("button", { name: title });
    expect(toggle).toHaveAttribute("aria-expanded", "false");
    await new Promise((r) => setTimeout(r, 20));
    expect(listCostRollup).not.toHaveBeenCalled();
    await userEvent.click(toggle);
    expect(toggle).toHaveAttribute("aria-expanded", "true");
    expect(await screen.findByText(empty)).toBeVisible();
    await userEvent.click(toggle);
    expect(screen.getByText(empty)).not.toBeVisible();
    await userEvent.click(toggle);
    expect(screen.getByText(empty)).toBeVisible();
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
    expect(screen.getByText(/uploaded files spend the deployment's daily budget: raise it, or turn off/)).toBeVisible();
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

const RM1 = "rm-0f3a9c";
const RM2 = "rm-77b1d2";
const rederived = (source: string, name: string, removal: string, day: string, cost: number, ops: number) => ({
  ...row(source, name, day, cost, ops),
  removal,
  operation: "worker.decision_rederive",
});

describe("The re-derivation spend panel", () => {
  beforeEach(() => as(["ORG_ADMIN"]));
  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
    useStore.setState({ whoami: null, identity: null });
  });

  // Fails when two removals of one source share a row, when a removal is named by its id
  // instead of its first day, or when the All sources row does not sum every row.
  it("lists each source's spend for each removal, the org's first", async () => {
    vi.mocked(listCostRollup).mockResolvedValue(
      answer([
        rederived(SUPPORT, "support", RM1, EARLIER, 0.5, 2),
        rederived(SUPPORT, "support", RM1, TODAY, 0.25, 1),
        rederived(SUPPORT, "support", RM2, TODAY, 1, 3),
        rederived(GONE, "", RM1, TODAY, 0.1, 1),
      ]),
    );
    const { container } = render(<DecisionRederiveSpendPanel />);
    const table = await screen.findByRole("table", { name: "Re-derivation spend" });
    expect(
      within(table)
        .getAllByRole("columnheader")
        .map((h) => h.textContent),
    ).toEqual(["Source", "Removal", "Last 7 days (UTC)", "Calls"]);
    expect(await tableRows("Re-derivation spend")).toEqual([
      ["All sources", "", "$1.85", "7"],
      ["support", `Removal of ${utcDay(TODAY)}`, "$1.00", "3"],
      ["support", `Removal of ${utcDay(EARLIER)}`, "$0.75", "3"],
      ["Removed source", `Removal of ${utcDay(TODAY)}`, "$0.10", "1"],
    ]);
    // The removal's id is its cell's tooltip, never its text.
    expect(within(table).queryByText(RM1)).toBeNull();
    expect(within(table).getAllByRole("note")).toHaveLength(3);
    // One org-wide read of the worker's rows, by source, removal and day, over 7 days.
    expect(vi.mocked(listCostRollup).mock.calls).toEqual([
      [
        { org: "acme", namespace: "team" },
        expect.objectContaining({
          orgWide: true,
          days: 7,
          operation: "worker.decision_rederive",
          groupBy: ["source", "removal", "day"],
        }),
      ],
    ]);
    expect(await axeViolations(container)).toEqual([]);
  });

  it("shows a skeleton while the read runs", () => {
    vi.mocked(listCostRollup).mockReturnValue(new Promise(() => {}));
    render(<DecisionRederiveSpendPanel />);
    expect(screen.getByRole("status", { name: "Loading re-derivation spend" })).toBeInTheDocument();
  });

  it("says a failed read failed, and Retry reads again", async () => {
    vi.mocked(listCostRollup)
      .mockRejectedValueOnce(new Error("cost.summary unavailable"))
      .mockResolvedValueOnce(answer([]));
    render(<DecisionRederiveSpendPanel />);
    expect(await screen.findByText("Couldn't load re-derivation spend")).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(await screen.findByText("No re-derivation spend in the last 7 days.")).toBeInTheDocument();
    expect(listCostRollup).toHaveBeenCalledTimes(2);
  });
});

describe("Health's re-derivation section", () => {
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

  it("?tab=rederive_spend opens Is it working scrolled to the section", async () => {
    as(["ORG_ADMIN"]);
    window.history.replaceState(null, "", "/admin/health?tab=rederive_spend");
    const scrolled = vi.spyOn(Element.prototype, "scrollIntoView");
    render(<Health />);
    expect(screen.getByRole("tab", { name: "Is it working" })).toHaveAttribute("aria-selected", "true");
    expect(scrolled.mock.contexts).toEqual([screen.getByRole("region", { name: "Re-derivation after removals" })]);
    expect(screen.getByText(/It is an erasure step, so it runs whatever a source's mining budget says/)).toBeVisible();
    expect(await screen.findByText("No re-derivation spend in the last 7 days.")).toBeVisible();
    expect(listCostRollup).toHaveBeenCalledTimes(1);
  });

  it.each([["ADMIN"], ["VIEWER"]])("is hidden from %s", async (role) => {
    as([role]);
    useStore.setState({ myNamespaces: [] });
    render(<Health />);
    fireEvent.mouseDown(screen.getByRole("tab", { name: "Is it working" }));
    await new Promise((r) => setTimeout(r, 20));
    expect(screen.queryByRole("heading", { name: "Re-derivation after removals", level: 2 })).toBeNull();
  });
});
