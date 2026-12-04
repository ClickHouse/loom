import { act, cleanup, render, screen, waitFor, within } from "../../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { listDefinitions, type DefinitionEntry, type DefinitionList } from "../../api/definitions";
import { useStore } from "../../lib/state";
import { axeViolations } from "../../test/axe";
import { must } from "../../test/must";
import { DefinitionsPanel } from "./Definitions";

vi.mock("../../api/definitions", () => ({ listDefinitions: vi.fn() }));
// A table of 120 rows drawn three times outlasts the default on a busy runner.
vi.setConfig({ testTimeout: 30_000 });

const entry = (key: string, term: string | null, over: Partial<DefinitionEntry> = {}): DefinitionEntry => ({
  memory_key: key,
  promoted_at: "2000-01-01 00:00:00",
  capped: false,
  term,
  aliases: [],
  verdict: "governed",
  lapse_reason: null,
  lost: [],
  ...over,
});

const ARR = entry("definition/arr", "ARR", { aliases: ["annual recurring revenue", "yearly revenue"] });
const REVENUE = entry("definition/revenue", "Revenue");
const BOOKINGS = entry("definition/bookings", "Bookings");
const CHURN = entry("definition/churn", "Churn", { verdict: "lapsed", lapse_reason: "changed" });

const answer = (definitions: DefinitionEntry[], over: Partial<DefinitionList> = {}): DefinitionList => ({
  count: definitions.length,
  ceiling: 500,
  definitions,
  ...over,
});

beforeEach(() => {
  useStore.setState({
    identity: { org: "acme", namespace: "team", agent: "loom-ui" },
    inspectedMemoryKey: null,
  });
});
afterEach(() => {
  cleanup();
  vi.clearAllMocks();
  vi.unstubAllGlobals();
});

/** Renders the panel over `list`, as its read on open answers it. */
async function show(list: DefinitionList) {
  vi.mocked(listDefinitions).mockResolvedValueOnce(list);
  const view = render(<DefinitionsPanel listReason={null} />);
  if (list.definitions.length > 0) await screen.findByRole("table", { name: "Shared definitions" });
  await waitFor(() => expect(view.container.querySelector('[aria-busy="true"]')).toBeNull());
  return view;
}

const table = () => screen.getByRole("table", { name: "Shared definitions" });
/** The row whose open button is named `name`: a definition's term, or its key. */
const rowOf = (name: string) => must(within(table()).getByRole("button", { name }).closest("tr"), `the row of ${name}`);
/** The row that shows `text`: one with no open button, or one of two with the same term. */
const rowWith = (text: string) => must(within(table()).getByText(text).closest("tr"), `the row with ${text}`);
const opens = (container: HTMLElement) => container.querySelectorAll("[data-row-open]");
/** The drawer made a change and closed, in one update. */
const closeAfterChange = () =>
  act(() => {
    useStore.getState().bumpMemoriesVersion();
    useStore.getState().inspect(null);
  });

describe("DefinitionsPanel", () => {
  it("reads once when it opens and makes no other call", async () => {
    const fetched = vi.fn();
    vi.stubGlobal("fetch", fetched);
    await show(answer([ARR, REVENUE]));
    expect(listDefinitions).toHaveBeenCalledTimes(1);
    expect(vi.mocked(listDefinitions).mock.calls[0][0]).toEqual({ org: "acme", namespace: "team" });
    expect(fetched).not.toHaveBeenCalled();
    expect(screen.getByRole("heading", { level: 2, name: "Shared definitions" })).toBeInTheDocument();
    expect(screen.getByText("2 shared")).toBeInTheDocument();
    // The term opens the definition; its aliases sit under it, on two lines at most.
    const aliases = within(rowOf("ARR")).getByText("annual recurring revenue · yearly revenue");
    expect(aliases.className).toContain("line-clamp-2");
  });

  it("shows each definition's status, and a lapsed one's reason with what to do", async () => {
    await show(answer([ARR, CHURN]));
    expect(within(rowOf("ARR")).getByText("Governed")).toBeInTheDocument();
    const lapsed = rowOf("Churn");
    expect(within(lapsed).getByText("Lapsed")).toBeInTheDocument();
    expect(
      within(lapsed).getByText(
        "Its definition was edited after it was shared. Open it and share the edited text, or revert the edit.",
      ),
    ).toBeInTheDocument();
    expect(within(rowOf("ARR")).queryByText(/Its definition/)).toBeNull();
  });

  it("shows a deleted or expired definition with its reason and no open button", async () => {
    const deleted = entry("definition/nps", "NPS", { verdict: "lapsed", lapse_reason: "gone" });
    const expired = entry("definition/csat", "CSAT", { verdict: "lapsed", lapse_reason: "expired" });
    const { container } = await show(answer([ARR, deleted, expired]));
    expect(
      within(rowWith("NPS")).getByText(
        "Its definition was deleted. Restore it from Memories → Recently deleted, or write the definition again under the same key.",
      ),
    ).toBeInTheDocument();
    expect(
      within(rowWith("CSAT")).getByText("Its definition is past its expiry. Write it again with no expiry."),
    ).toBeInTheDocument();
    // The memory drawer finds neither: each term is text, and only ARR opens.
    expect(within(rowWith("NPS")).queryByRole("button")).toBeNull();
    expect(within(rowWith("CSAT")).queryByRole("button")).toBeNull();
    expect(opens(container)).toHaveLength(1);
  });

  it("shows a lapsed definition with a reason it does not know as lapsed", async () => {
    await show(answer([entry("definition/nps", "NPS", { verdict: "lapsed", lapse_reason: "frozen" })]));
    const row = rowOf("NPS");
    expect(within(row).getByText("Lapsed")).toBeInTheDocument();
    expect(within(row).queryByText(/frozen/)).toBeNull();
    expect(within(row).queryByText(/Its definition|shared text/)).toBeNull();
  });

  it("shows the names another definition serves by that definition's term, and opens it", async () => {
    const loser = {
      ...ARR,
      lost: [
        { name: "Annual revenue", winner: "definition/revenue" },
        { name: "yearly revenue", winner: "definition/revenue" },
      ],
    };
    // A winner the answer does not list is shown by its key.
    const stray = entry("definition/mrr", "MRR", { lost: [{ name: "monthly", winner: "definition/gone" }] });
    await show(answer([loser, REVENUE, stray]));
    const row = rowOf("ARR");
    expect(within(row).getByText(/"Annual revenue", "yearly revenue" are served by/)).toBeInTheDocument();
    expect(within(rowOf("MRR")).getByText(/"monthly" is served by/)).toBeInTheDocument();
    expect(within(rowOf("MRR")).getByRole("button", { name: "Open definition/gone" })).toBeInTheDocument();
    // A row that loses no name says so with a dash, and one winner needs no menu.
    expect(within(rowOf("Revenue")).getByText("—")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /^Actions for/ })).toBeNull();
    await userEvent.click(within(row).getByRole("button", { name: "Open Revenue" }));
    expect(useStore.getState().inspectedMemoryKey).toBe("definition/revenue");
    expect(useStore.getState().inspectedAgent).toBe("-");
  });

  it("puts the winners in the row's menu when more than one definition serves its names", async () => {
    const loser = {
      ...ARR,
      lost: [
        { name: "yearly revenue", winner: "definition/revenue" },
        { name: "annual recurring revenue", winner: "definition/bookings" },
      ],
    };
    await show(answer([loser, REVENUE, BOOKINGS]));
    const row = rowOf("ARR");
    expect(within(row).getByText('"yearly revenue" is served by Revenue')).toBeInTheDocument();
    expect(within(row).getByText('"annual recurring revenue" is served by Bookings')).toBeInTheDocument();
    // The winners are plain text in the cell: the menu is the row's one other action.
    expect(within(row).queryByRole("button", { name: "Open Revenue" })).toBeNull();
    expect(within(rowOf("Revenue")).queryByRole("button", { name: /^Actions for/ })).toBeNull();
    await userEvent.click(within(row).getByRole("button", { name: "Actions for ARR" }));
    expect(await screen.findByRole("menuitem", { name: "Open Revenue" })).toBeInTheDocument();
    await userEvent.click(screen.getByRole("menuitem", { name: "Open Bookings" }));
    expect(useStore.getState().inspectedMemoryKey).toBe("definition/bookings");
    expect(useStore.getState().inspectedAgent).toBe("-");
  });

  it("tells two definitions with one term apart by their keys", async () => {
    const sales = entry("definition/arr-sales", "ARR");
    const finance = entry("definition/arr-finance", "ARR", {
      lost: [{ name: "ARR", winner: "definition/arr-sales" }],
    });
    await show(answer([sales, finance, REVENUE]));
    // Each row shows its own key under the term; a term listed once needs none.
    expect(within(rowWith("definition/arr-sales")).getByText("—")).toBeInTheDocument();
    expect(within(rowOf("Revenue")).queryByText("definition/revenue")).toBeNull();
    // Each open button is named by term and key: the row list is one tab stop on them.
    expect(screen.getByRole("button", { name: "ARR (definition/arr-sales)" })).toHaveTextContent(/^ARR$/);
    expect(screen.getByRole("button", { name: "ARR (definition/arr-finance)" })).toHaveTextContent(/^ARR$/);
    const loser = rowWith("definition/arr-finance");
    await userEvent.click(within(loser).getByRole("button", { name: "Open ARR (definition/arr-sales)" }));
    expect(useStore.getState().inspectedMemoryKey).toBe("definition/arr-sales");
  });

  it("names each winner by its key in the menu when two winners have one term", async () => {
    const sales = entry("definition/arr-sales", "ARR");
    const finance = entry("definition/arr-finance", "ARR", { aliases: ["run rate"] });
    const loser = entry("definition/arr-ops", "ARR", {
      aliases: ["run rate"],
      lost: [
        { name: "ARR", winner: "definition/arr-sales" },
        { name: "run rate", winner: "definition/arr-finance" },
      ],
    });
    await show(answer([sales, finance, loser]));
    const row = rowWith("definition/arr-ops");
    expect(within(row).getByText(/"ARR" is served by ARR/)).toHaveTextContent(
      '"ARR" is served by ARR (definition/arr-sales)',
    );
    await userEvent.click(within(row).getByRole("button", { name: "Actions for ARR (definition/arr-ops)" }));
    expect(await screen.findByRole("menuitem", { name: "Open ARR (definition/arr-sales)" })).toBeInTheDocument();
    await userEvent.click(screen.getByRole("menuitem", { name: "Open ARR (definition/arr-finance)" }));
    expect(useStore.getState().inspectedMemoryKey).toBe("definition/arr-finance");
  });

  it("shows an entry past the ceiling by its key as not checked", async () => {
    const past = entry("definition/old", null, { capped: true, verdict: null });
    await show(answer([ARR, past], { count: 2, ceiling: 1 }));
    const row = rowOf("definition/old");
    expect(within(row).getByRole("button", { name: "definition/old" })).toBeInTheDocument();
    expect(within(row).getByText("Not checked")).toBeInTheDocument();
    expect(within(row).getByText("Only the 1 most recently shared are checked.")).toBeInTheDocument();
    await userEvent.click(within(row).getByRole("button", { name: "definition/old" }));
    expect(useStore.getState().inspectedMemoryKey).toBe("definition/old");
    expect(useStore.getState().inspectedAgent).toBe("-");
  });

  it("says how many were checked when the namespace holds more than the ceiling", async () => {
    const past = entry("definition/old", null, { capped: true, verdict: null });
    await show(answer([ARR, past], { count: 620, ceiling: 500 }));
    expect(screen.getByText("500 of 620 checked")).toBeInTheDocument();
    expect(screen.queryByText(/ shared$/)).toBeNull();
    expect(screen.getByText("The 2 most recently shared are listed.")).toBeInTheDocument();
  });

  it("draws the first 50 definitions and the rest a step at a time", async () => {
    const many = Array.from({ length: 120 }, (_, i) => entry(`definition/t${i}`, `Term ${i}`));
    const { container } = await show(answer(many));
    expect(opens(container)).toHaveLength(50);
    expect(screen.queryByText(/most recently shared are listed/)).toBeNull();
    await userEvent.click(screen.getByRole("button", { name: "Show 50 more" }));
    expect(opens(container)).toHaveLength(100);
    await userEvent.click(screen.getByRole("button", { name: "Show 20 more" }));
    expect(opens(container)).toHaveLength(120);
    // The last press removes its button: the first row it added takes the focus.
    expect(screen.queryByRole("button", { name: /^Show \d+ more$/ })).toBeNull();
    expect(screen.getByRole("button", { name: "Term 100" })).toHaveFocus();
  });

  it("shows the empty state", async () => {
    await show(answer([]));
    expect(await screen.findByText("No shared definitions")).toBeInTheDocument();
    expect(screen.queryByRole("table")).toBeNull();
    expect(screen.getByText("0 shared")).toBeInTheDocument();
  });

  it("shows an error with a retry", async () => {
    vi.mocked(listDefinitions).mockRejectedValueOnce(new Error("boom"));
    render(<DefinitionsPanel listReason={null} />);
    expect(await screen.findByText("Couldn't load shared definitions")).toBeInTheDocument();
    expect(screen.queryByText("No shared definitions")).toBeNull();
    vi.mocked(listDefinitions).mockResolvedValueOnce(answer([ARR]));
    await userEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(await within(await screen.findByRole("table")).findByText("ARR")).toBeInTheDocument();
    expect(listDefinitions).toHaveBeenCalledTimes(2);
  });

  it("shows the reason in place of the list and reads nothing", async () => {
    const needs = "Needs admin on team. An admin of it can grant that.";
    const { container } = render(<DefinitionsPanel listReason={needs} />);
    expect(screen.getByText(needs)).toBeVisible();
    // Past the read's own tick: none was started.
    await act(async () => {});
    expect(listDefinitions).not.toHaveBeenCalled();
    expect(screen.queryByRole("table")).toBeNull();
    expect(screen.queryByRole("heading")).toBeNull();
    expect(container.querySelector('[aria-busy="true"]')).toBeNull();
  });

  it("reads again after a change made in the drawer, keeping the rows on screen", async () => {
    const { container } = await show(answer([ARR, CHURN]));
    let land: (list: DefinitionList) => void = () => {};
    vi.mocked(listDefinitions).mockImplementationOnce(() => new Promise((r) => (land = r)));
    await userEvent.click(screen.getByRole("button", { name: "Churn" }));
    // The drawer saved an edit and stays open.
    act(() => useStore.getState().bumpMemoriesVersion());
    await waitFor(() => expect(listDefinitions).toHaveBeenCalledTimes(2));
    expect(table()).toHaveAttribute("aria-busy", "true");
    expect(within(rowOf("Churn")).getByText("Lapsed")).toBeInTheDocument();
    await act(async () => land(answer([ARR, { ...CHURN, verdict: "governed", lapse_reason: null }])));
    expect(table()).not.toHaveAttribute("aria-busy");
    expect(within(rowOf("Churn")).getByText("Governed")).toBeInTheDocument();
    // Its row is still listed, so the drawer's close leaves the focus to the drawer.
    act(() => useStore.getState().inspect(null));
    expect(container.firstElementChild).not.toHaveFocus();
  });

  it("moves focus to the panel when the definition it opened is gone once the drawer closes", async () => {
    const { container } = await show(answer([ARR, CHURN]));
    let land: (list: DefinitionList) => void = () => {};
    vi.mocked(listDefinitions).mockImplementationOnce(() => new Promise((r) => (land = r)));
    await userEvent.click(screen.getByRole("button", { name: "Churn" }));
    expect(useStore.getState().inspectedMemoryKey).toBe("definition/churn");
    // The drawer stopped sharing it.
    closeAfterChange();
    // The read is still out: the row and the focus stay where they are.
    await waitFor(() => expect(listDefinitions).toHaveBeenCalledTimes(2));
    expect(container.firstElementChild).not.toHaveFocus();
    await act(async () => land(answer([ARR])));
    expect(within(table()).queryByText("Churn")).toBeNull();
    expect(container.firstElementChild).toHaveFocus();
  });

  it("moves focus to the row's term when the link that opened the drawer is gone and its row stays", async () => {
    const loser = { ...ARR, lost: [{ name: "yearly revenue", winner: "definition/revenue" }] };
    await show(answer([loser, REVENUE]));
    let land: (list: DefinitionList) => void = () => {};
    vi.mocked(listDefinitions).mockImplementationOnce(() => new Promise((r) => (land = r)));
    await userEvent.click(within(rowOf("ARR")).getByRole("button", { name: "Open Revenue" }));
    // The drawer stopped sharing Revenue: ARR loses no name to it.
    closeAfterChange();
    await waitFor(() => expect(listDefinitions).toHaveBeenCalledTimes(2));
    await act(async () => land(answer([ARR])));
    expect(screen.queryByRole("button", { name: "Open Revenue" })).toBeNull();
    expect(screen.getByRole("button", { name: "ARR" })).toHaveFocus();
  });

  it("moves focus to the row's term when the menu that opened the drawer is gone and its row stays", async () => {
    const one = { ...ARR, lost: [{ name: "yearly revenue", winner: "definition/revenue" }] };
    const two = { ...ARR, lost: [...one.lost, { name: "annual recurring revenue", winner: "definition/bookings" }] };
    await show(answer([two, REVENUE, BOOKINGS]));
    let land: (list: DefinitionList) => void = () => {};
    vi.mocked(listDefinitions).mockImplementationOnce(() => new Promise((r) => (land = r)));
    await userEvent.click(within(rowOf("ARR")).getByRole("button", { name: "Actions for ARR" }));
    await userEvent.click(await screen.findByRole("menuitem", { name: "Open Bookings" }));
    // The drawer stopped sharing Bookings: one winner is left, and one winner is a link.
    closeAfterChange();
    await waitFor(() => expect(listDefinitions).toHaveBeenCalledTimes(2));
    await act(async () => land(answer([one, REVENUE])));
    expect(screen.queryByRole("button", { name: "Actions for ARR" })).toBeNull();
    expect(screen.getByRole("button", { name: "ARR" })).toHaveFocus();
  });

  it("moves focus to the panel when the read after a change fails", async () => {
    const { container } = await show(answer([ARR, CHURN]));
    vi.mocked(listDefinitions).mockRejectedValueOnce(new Error("boom"));
    await userEvent.click(screen.getByRole("button", { name: "Churn" }));
    closeAfterChange();
    // The error takes the table's place, and with it the term that held the focus.
    expect(await screen.findByText("Couldn't load shared definitions")).toBeInTheDocument();
    expect(container.firstElementChild).toHaveFocus();
  });

  it("has no axe violation", async () => {
    const loser = {
      ...ARR,
      lost: [
        { name: "yearly revenue", winner: "definition/revenue" },
        { name: "annual recurring revenue", winner: "definition/bookings" },
      ],
    };
    const one = { ...BOOKINGS, lost: [{ name: "orders", winner: "definition/revenue" }] };
    const deleted = entry("definition/nps", "NPS", { verdict: "lapsed", lapse_reason: "gone" });
    const past = entry("definition/old", null, { capped: true, verdict: null });
    const { container } = await show(answer([loser, REVENUE, one, CHURN, deleted, past], { count: 9, ceiling: 5 }));
    expect(await axeViolations(container)).toEqual([]);
    cleanup();
    const empty = await show(answer([]));
    await screen.findByText("No shared definitions");
    expect(await axeViolations(empty.container)).toEqual([]);
  });
});
