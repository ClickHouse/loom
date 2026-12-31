/**
 * The passage panel's facets: the fields the place's sources declare, the values of the
 * counted ones with the counts the answer gives, a value that filters by itself, a swap of
 * the counted fields within the server's limit, a filter control by declared type for a
 * field not counted, the facet picks in the address, each state the counts can be in, the
 * toggles reached by Tab and flipped by Space, a pick no control shows listed to remove,
 * a field masked for the reader counted as text and never filtered by, a later page that
 * keeps the first page's counts, and a person field that is not counted where a namespace
 * denies person grouping, a masked one too, with a refusal announced in its place.
 */
import { act, cleanup, fireEvent, render, renderHook, screen, waitFor, within } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api")>()),
  getNamespace: vi.fn(),
  searchKnowledge: vi.fn(),
}));
vi.mock("../api/knowledgeSources", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api/knowledgeSources")>()),
  listKnowledgeSources: vi.fn(),
}));
import {
  getNamespace,
  type KnowledgeHit,
  type KnowledgeSearchResult,
  type NamespaceInfo,
  passageFilterFields,
  searchKnowledge,
} from "../api";
import { listKnowledgeSources } from "../api/knowledgeSources";
import { dayBound } from "../components/DateRange";
import { ApiError } from "../lib/errors";
import { facetFilters, readFacetPicks, setPick, togglePick, writeFacetPicks } from "../lib/facetAddress";
import type { KnowledgeSourceList } from "../lib/knowledgeSources";
import { axeViolations } from "../test/axe";
import { defaultCounted, type FacetFieldsRead, uncountable, useCountedFields } from "./LibraryFacets";
import { LibraryPassages } from "./LibraryPassages";

const identity = { org: "o", namespace: "docs" };

/** Declared types by field, as the panel reads them. */
const typed = (types: Record<string, string[]>) => new Map(Object.entries(types));

const DECLARED = [
  { field: "component", types: ["keyword"] },
  { field: "severity", types: ["enum"] },
  { field: "opened", types: ["datetime"] },
  { field: "points", types: ["number"] },
  { field: "home_page", types: ["address"] },
  { field: "release", types: ["keyword", "version"] },
  { field: "mixed", types: ["keyword", "number"] },
];

function declares(over: Partial<KnowledgeSourceList> = {}) {
  vi.mocked(listKnowledgeSources).mockResolvedValue({
    sources: [],
    enabled: true,
    facet_fields: DECLARED,
    facet_count_fields_max: 2,
    ...over,
  });
}

const HIT: KnowledgeHit = {
  source_uri: "repo://handbook/retention.md",
  chunk_idx: 0,
  content: "Raw events are kept for 30 days.",
  section: "Retention",
  score: 0.8,
  revision: 1,
  format: "md",
  block_type: "paragraph",
  keys_matched: [],
};

const COUNTS: KnowledgeSearchResult["facet_counts"] = {
  component: {
    values: Array.from({ length: 12 }, (_, i) => ({ value: `part-${i}`, count: 20 - i })),
    other_count: 5,
    distinct_values: 14,
    missing: 2,
  },
  severity: { values: [{ value: "high", count: 3 }], other_count: 0, distinct_values: 1, missing: 0 },
};

function answers(found: Partial<KnowledgeSearchResult> = {}) {
  vi.mocked(searchKnowledge).mockResolvedValue({ results: [], facet_counts: COUNTS, ...found });
}

/** The fields the last search sent, by the op's names. */
const sent = (call = -1) => passageFilterFields(vi.mocked(searchKnowledge).mock.calls.at(call)?.[3]?.filters ?? {});
const facets = () => screen.getByRole("region", { name: "Facets" });

/** Presses Tab until `target` holds the focus, at most `presses` times; whether it does. */
async function tabTo(user: ReturnType<typeof userEvent.setup>, target: Element, presses = 100) {
  for (let i = 0; i < presses && document.activeElement !== target; i++) await user.tab();
  return document.activeElement === target;
}

async function find() {
  render(
    <main>
      <LibraryPassages identity={identity} navEnabled onHitsShown={vi.fn()} onOpen={vi.fn()} />
    </main>,
  );
  const user = userEvent.setup();
  await screen.findByRole("region", { name: "Facets" });
  await user.type(screen.getByLabelText("Passage to find"), "outage");
  await user.click(screen.getByRole("button", { name: "Find" }));
  return user;
}

describe("facet address", () => {
  // Fails when a value holding a comma or a colon, or a range bound, does not survive the
  // address.
  it("keeps every pick, a value's comma and colon and each bound", () => {
    let picks = togglePick([], "component", "a,b:c");
    picks = togglePick(picks, "component", "d");
    picks = [...picks, { field: "points", op: ">=", value: "3" }, { field: "opened", op: "<=", value: "2026-03-01" }];
    const text = writeFacetPicks(picks);
    expect(text).toBe("component:a%2Cb%3Ac,component:d,points:>=3,opened:<=2026-03-01");
    expect(readFacetPicks(text)).toEqual(picks);
    expect(facetFilters(picks, typed({ component: ["keyword"], points: ["number"], opened: ["datetime"] }))).toEqual({
      component: ["a,b:c", "d"],
      points: { gte: 3 },
      opened: { lte: dayBound("2026-03-01", true) },
    });
    // A second press takes the value out; a malformed pair is skipped.
    expect(togglePick(picks, "component", "d").filter((p) => p.value === "d")).toEqual([]);
    expect(readFacetPicks("Bad:x,nofield,ok:%E0%A4%A,ok:y")).toEqual([{ field: "ok", op: "=", value: "y" }]);
  });

  // Fails when a bound that reads as a number is sent as one for a field of another type:
  // the version 26.10 would read as 26.1.
  it("sends a bound as a number for a number or duration field alone", () => {
    const picks = readFacetPicks("release:>=26.10,wait:<=90,points:>=3");
    expect(
      facetFilters(picks, typed({ release: ["version"], wait: ["duration"], points: ["keyword", "number"] })),
    ).toEqual({
      release: { gte: "26.10" },
      wait: { lte: 90 },
      points: { gte: "3" },
    });
    expect(facetFilters(picks)).toEqual({ release: { gte: "26.10" }, wait: { lte: "90" }, points: { gte: "3" } });
  });

  // Fails when a pick of a field the place does not declare is sent, which the server
  // refuses the whole search for, or when one is dropped while the fields are not known.
  it("sends the picks of declared fields alone once the fields are known", () => {
    const picks = readFacetPicks("component:a,constructor:b,ticket:>=4");
    expect(facetFilters(picks, typed({ component: ["keyword"] }))).toEqual({ component: ["a"] });
    expect(facetFilters(picks, typed({ constructor: ["keyword"] }))).toEqual({ constructor: ["b"] });
    expect(facetFilters(picks)).toEqual({ component: ["a"], constructor: ["b"], ticket: { gte: "4" } });
  });

  // Fails when one value is sent as a list, a range sends an unset bound, or an empty pick
  // or count list is sent at all.
  it("sends one value as itself, several as a list and a range by its bounds", () => {
    expect(
      passageFilterFields({
        facets: { component: ["a"], severity: ["high", "low"], points: { gte: 3 }, empty: [] },
        facetCounts: ["component"],
      }),
    ).toEqual({
      facets: { component: "a", severity: ["high", "low"], points: { gte: 3 } },
      facet_counts: ["component"],
    });
    expect(passageFilterFields({ facets: {}, facetCounts: [] })).toEqual({});
  });

  // Fails when a field whose values are about one per item, or a person field, is counted
  // at first.
  it("counts at first the fields whose values repeat, in field order", () => {
    expect(defaultCounted(DECLARED, 8)).toEqual(["component", "severity", "release"]);
    expect(defaultCounted(DECLARED, 1)).toEqual(["component"]);
    const people = [
      { field: "assignee", types: ["person"] },
      { field: "owner", types: ["keyword", "person"] },
    ];
    expect(defaultCounted([...people, ...DECLARED], 8)).toEqual(["component", "severity", "release"]);
  });

  // Fails when a masked person field is counted where person grouping is off, or cannot be
  // turned on where it is allowed: the denial applies before masking, which counts the
  // field as the one value `masked` only where the namespace lets it be grouped.
  it("counts a masked person field only where person grouping is on", () => {
    const masked = { field: "assignee", types: ["person"], masked: true };
    const off = { deniedIn: ["docs"], fields: [] };
    expect([uncountable(masked, off), uncountable(masked, null)]).toEqual([true, false]);
    const denied: FacetFieldsRead = { status: "ready", fields: [masked], max: 2, personOff: off };
    const allowed: FacetFieldsRead = { status: "ready", fields: [masked], max: 2 };
    const { result, rerender } = renderHook(({ read }) => useCountedFields(read, "a"), {
      initialProps: { read: denied },
    });
    act(() => result.current.toggle("assignee"));
    expect(result.current.counted).toEqual([]);
    rerender({ read: allowed });
    expect(result.current.counted).toEqual(["assignee"]);
  });

  // Fails when the note of a refused person count is still said in another place.
  it("says a refused person count only in its place", () => {
    const read: FacetFieldsRead = { status: "ready", fields: [{ field: "assignee", types: ["person"] }], max: 2 };
    const { result, rerender } = renderHook(({ place }) => useCountedFields(read, place), {
      initialProps: { place: "a" },
    });
    act(() => result.current.toggle("assignee"));
    act(() => void result.current.personRefused({ deniedIn: ["ns2"], fields: ["assignee"] }));
    expect(result.current.note).toBe("Person grouping is off in ns2; stopped counting assignee");
    rerender({ place: "b" });
    expect(result.current.note).toBe("");
  });
});

describe("LibraryFacets", () => {
  beforeEach(() => {
    declares();
    vi.mocked(getNamespace).mockResolvedValue(null);
  });
  afterEach(() => {
    cleanup();
    vi.resetAllMocks();
    history.replaceState(null, "", "/");
  });

  // Fails when the counts are not asked for, a value list is cut silently or without
  // "Show more", or a value does not filter the next search through the address.
  it("lists the counted values as answered and filters by a value", async () => {
    answers();
    const user = await find();
    await waitFor(() => expect(sent().facet_counts).toEqual(["component", "severity"]));
    const values = await screen.findByRole("list", { name: "Values of component" });
    expect(within(values).getAllByRole("button")).toHaveLength(10);
    expect(within(values).getByRole("button", { name: "part-0, 20" })).toHaveAttribute("aria-pressed", "false");
    expect(facets()).toHaveTextContent("Other 5");
    expect(facets()).toHaveTextContent("No value 2");
    await user.click(screen.getByRole("button", { name: "Show 2 more" }));
    expect(within(values).getAllByRole("button")).toHaveLength(12);

    await user.click(within(values).getByRole("button", { name: "part-3, 17" }));
    await waitFor(() => expect(sent().facets).toEqual({ component: "part-3" }));
    expect(new URLSearchParams(window.location.search).get("passage_facets")).toBe("component:part-3");
    await waitFor(() =>
      expect(within(values).getByRole("button", { name: "part-3, 17" })).toHaveAttribute("aria-pressed", "true"),
    );
    expect(await axeViolations(document.body)).toEqual([]);
  });

  // Fails when turning a field on asks more fields than the server counts, or the swap is
  // not said.
  it("swaps the counted fields within the limit and says so", async () => {
    answers();
    const user = await find();
    await screen.findByRole("list", { name: "Values of component" });
    await user.click(within(facets()).getByText("More fields"));
    await user.click(screen.getByRole("button", { name: "Count release" }));
    await waitFor(() => expect(sent().facet_counts).toEqual(["severity", "release"]));
    expect(facets()).toHaveTextContent("Counting release instead of component; 2 fields are counted at once");
    expect(screen.getByRole("button", { name: "Count component" })).toHaveAttribute("aria-pressed", "false");
    expect(screen.getByRole("button", { name: "Count release" })).toHaveAttribute("aria-pressed", "true");
  });

  // Fails when a pick on a counted field that no value shows (a value typed in another
  // case, a bound set before the field was counted) cannot be seen or taken out.
  it("lists a counted field's picks that no value shows, each removable", async () => {
    history.replaceState(null, "", "/?passage_facets=severity:HIGH");
    answers();
    const user = await find();
    const values = await screen.findByRole("list", { name: "Values of severity" });
    expect(within(values).getByRole("button", { name: "high, 3" })).toHaveAttribute("aria-pressed", "false");
    const typed = screen.getByRole("list", { name: "Other filters on severity" });
    expect(within(typed).getByText("HIGH")).toBeInTheDocument();

    await user.click(within(facets()).getByText("More fields"));
    await user.type(screen.getByLabelText("points from"), "3");
    await waitFor(() => expect(sent().facets).toEqual({ severity: "HIGH", points: { gte: 3 } }));
    await user.click(screen.getByRole("button", { name: "Count points" }));
    const bounds = await screen.findByRole("list", { name: "Other filters on points" });
    await user.click(within(bounds).getByRole("button", { name: "Remove points from 3" }));
    await waitFor(() => expect(sent().facets).toEqual({ severity: "HIGH" }));
    await user.click(screen.getByRole("button", { name: "Remove severity HIGH" }));
    await waitFor(() => expect(sent().facets).toBeUndefined());
    expect(new URLSearchParams(window.location.search).get("passage_facets")).toBeNull();
    expect(screen.queryByRole("list", { name: /^Other filters on / })).toBeNull();
  });

  // Fails when a field filters by a value and a range at once: the search sends only one
  // of them while the panel shows both as active.
  it("keeps a field's picks to values or a range", async () => {
    const points = { values: [{ value: "5", count: 2 }], other_count: 0, distinct_values: 1, missing: 0 };
    answers({ facet_counts: { ...COUNTS, points } });
    const user = await find();
    await screen.findByRole("list", { name: "Values of component" });
    await user.click(within(facets()).getByText("More fields"));
    await user.type(screen.getByLabelText("points from"), "3");
    await waitFor(() => expect(sent().facets).toEqual({ points: { gte: 3 } }));
    await user.click(screen.getByRole("button", { name: "Count points" }));
    const values = await screen.findByRole("list", { name: "Values of points" });
    await user.click(within(values).getByRole("button", { name: "5, 2" }));
    await waitFor(() => expect(sent().facets).toEqual({ points: "5" }));
    expect(new URLSearchParams(window.location.search).get("passage_facets")).toBe("points:5");
    expect(screen.queryByRole("list", { name: "Other filters on points" })).toBeNull();

    // A bound set on the field takes the place of its value.
    expect(setPick(readFacetPicks("points:5,points:6,severity:high"), "points", ">=", "3")).toEqual([
      { field: "severity", op: "=", value: "high" },
      { field: "points", op: ">=", value: "3" },
    ]);
  });

  // Fails when a field shown as a filter only takes a control that ignores its type.
  it("filters an uncounted field by a control of its type", async () => {
    answers();
    const user = await find();
    await screen.findByRole("list", { name: "Values of component" });
    await user.click(within(facets()).getByText("More fields"));
    await user.type(screen.getByLabelText("points from"), "3");
    await waitFor(() => expect(sent().facets).toEqual({ points: { gte: 3 } }));
    const opened = screen.getByRole("group", { name: "opened" });
    fireEvent.change(within(opened).getByLabelText("To"), { target: { value: "2026-03-01" } });
    await waitFor(() =>
      expect(sent().facets).toEqual({ points: { gte: 3 }, opened: { lte: dayBound("2026-03-01", true) } }),
    );
    fireEvent.change(within(opened).getByLabelText("From"), { target: { value: "2026-01-01" } });
    fireEvent.change(within(opened).getByLabelText("To"), { target: { value: "2026-01-31" } });
    expect(new URLSearchParams(window.location.search).get("passage_facets")).toBe(
      "points:>=3,opened:>=2026-01-01,opened:<=2026-01-31",
    );
    await waitFor(() =>
      expect(sent().facets).toEqual({
        points: { gte: 3 },
        opened: { gte: dayBound("2026-01-01"), lte: dayBound("2026-01-31", true) },
      }),
    );
    await user.type(screen.getByLabelText("Filter by home_page"), "example.com");
    await waitFor(() => expect((sent().facets as Record<string, unknown>).home_page).toBe("example.com"));
    expect(screen.getByLabelText("Filter by mixed")).toBeInTheDocument();
  });

  // Fails when a Count toggle or a value cannot be reached by Tab, or Space does not flip it.
  it("reaches each toggle and value by Tab, and Space flips one", async () => {
    answers();
    const user = await find();
    const values = (field: string) => screen.getByRole("list", { name: `Values of ${field}` });
    await screen.findByRole("list", { name: "Values of component" });
    // In the order of the page, so each is reached by Tab from the one before.
    const toggles = [
      screen.getByRole("button", { name: "Count component" }),
      ...within(values("component")).getAllByRole("button"),
      screen.getByRole("button", { name: "Count severity" }),
      ...within(values("severity")).getAllByRole("button"),
    ];
    for (const toggle of toggles) expect(await tabTo(user, toggle), toggle.textContent ?? "").toBe(true);

    await user.keyboard(" ");
    await waitFor(() => expect(sent().facets).toEqual({ severity: "high" }));
    await waitFor(() =>
      expect(within(values("severity")).getByRole("button", { name: "high, 3" })).toHaveAttribute(
        "aria-pressed",
        "true",
      ),
    );
    expect(await tabTo(user, screen.getByRole("button", { name: "Count component" }))).toBe(true);
    await user.keyboard(" ");
    await waitFor(() => expect(sent().facet_counts).toEqual(["severity"]));
  });

  // Fails when a search still running shows no sign that its counts are on their way, or
  // lets a field be turned on or off before they land.
  it("shows a skeleton per counted field while the search runs, its toggles disabled", async () => {
    const lands: Array<(found: KnowledgeSearchResult) => void> = [];
    vi.mocked(searchKnowledge).mockImplementation(() => new Promise((resolve) => lands.push(resolve)));
    await find();
    expect(await screen.findByRole("status", { name: "Counting component" })).toBeInTheDocument();
    expect(screen.getByRole("status", { name: "Counting severity" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Count component" })).toBeDisabled();
    expect(screen.queryByRole("list", { name: "Values of component" })).toBeNull();

    await act(async () => lands[0]({ results: [], facet_counts: COUNTS }));
    await screen.findByRole("list", { name: "Values of component" });
    expect(screen.queryByRole("status", { name: "Counting component" })).toBeNull();
    expect(screen.getByRole("button", { name: "Count component" })).toBeEnabled();
  });

  // Fails when counts that left items out read as whole, or counts that could not be read
  // offer no way to read them again.
  it("says when the counts leave items out or could not be read", async () => {
    answers({ coverage: coverageWith("partial", "access_lists") });
    await find();
    await waitFor(() =>
      expect(facets()).toHaveTextContent("Counts leave out some items (too many access lists to check)"),
    );

    cleanup();
    answers({ facet_counts: undefined, coverage: coverageWith("unavailable", "INTERNAL_ERROR") });
    const user = await find();
    await screen.findByText("Counts could not be read");
    const before = vi.mocked(searchKnowledge).mock.calls.length;
    await user.click(within(facets()).getByRole("button", { name: "Retry" }));
    await waitFor(() => expect(vi.mocked(searchKnowledge).mock.calls.length).toBe(before + 1));
  });

  // Fails when a place with no declared field shows controls, or a failed read of the
  // fields hides how to read them again.
  // The Retry of the panel's failed read: the filter row's Source choice, which reads the
  // same list, offers its own beside it.
  const facetsRetry = async () => {
    const failed = (await screen.findByText("Couldn't load facets")).closest<HTMLElement>('[role="alert"]');
    return within(failed ?? document.body).getByRole("button", { name: "Retry" });
  };

  it("says when no facet is declared and when the fields could not be read", async () => {
    declares({ facet_fields: [] });
    render(<LibraryPassages identity={identity} navEnabled onHitsShown={vi.fn()} onOpen={vi.fn()} />);
    await screen.findByText("No facets declared here");
    expect(screen.queryByRole("button", { name: /^Count / })).toBeNull();

    cleanup();
    vi.mocked(listKnowledgeSources).mockRejectedValue(
      new ApiError({ status: 503, code: "UNAVAILABLE", message: "down" }),
    );
    render(<LibraryPassages identity={identity} navEnabled onHitsShown={vi.fn()} onOpen={vi.fn()} />);
    const user = userEvent.setup();
    const retry = await facetsRetry();
    declares();
    await user.click(retry);
    await screen.findByRole("region", { name: "Facets" });

    // A source list whose declared fields could not be read is a failed read, not none.
    cleanup();
    declares({ facet_fields: null });
    render(<LibraryPassages identity={identity} navEnabled onHitsShown={vi.fn()} onOpen={vi.fn()} />);
    const again = await facetsRetry();
    expect(screen.queryByText("No facets declared here")).toBeNull();
    declares();
    await user.click(again);
    await screen.findByRole("region", { name: "Facets" });
  });

  // Fails when a pick carried from a place that declares its field is sent here, where the
  // search is refused for it, or cannot be seen and taken out.
  it("leaves out and lists a pick of a field the place does not declare", async () => {
    history.replaceState(null, "", "/?passage_facets=ticket:T-1,component:part-3");
    answers();
    const user = await find();
    await waitFor(() => expect(sent().facet_counts).toEqual(["component", "severity"]));
    expect(sent().facets).toEqual({ component: "part-3" });
    expect(facets()).toHaveTextContent("Not applied: no source here declares these fields.");
    const notHere = screen.getByRole("list", { name: "Filters not applied here" });
    expect(within(notHere).getByText("ticket: T-1")).toBeInTheDocument();
    await user.click(within(notHere).getByRole("button", { name: "Remove ticket T-1" }));
    expect(new URLSearchParams(window.location.search).get("passage_facets")).toBe("component:part-3");
    expect(screen.queryByRole("list", { name: "Filters not applied here" })).toBeNull();

    // A place that declares no field lists them all.
    cleanup();
    history.replaceState(null, "", "/?passage_facets=ticket:T-1");
    declares({ facet_fields: [] });
    render(<LibraryPassages identity={identity} navEnabled onHitsShown={vi.fn()} onOpen={vi.fn()} />);
    await screen.findByText("No facets declared here");
    expect(screen.getByRole("list", { name: "Filters not applied here" })).toHaveTextContent("ticket: T-1");
  });

  // Fails when a masked field's count is a filter, which the server refuses, a filter on
  // it that the address carries is sent or cannot be taken out, the field takes a filter
  // control, or it takes a place among the fields counted at first.
  it("shows a masked field's counts as text and sends no filter on it", async () => {
    history.replaceState(null, "", "/?passage_facets=customer:masked,component:part-3");
    declares({ facet_fields: [{ field: "customer", types: ["keyword"], masked: true }, ...DECLARED] });
    const customer = { values: [{ value: "masked", count: 4 }], other_count: 0, distinct_values: 1, missing: 1 };
    answers({ facet_counts: { ...COUNTS, customer } });
    const user = await find();
    await waitFor(() => expect(sent().facet_counts).toEqual(["component", "severity"]));
    expect(sent().facets).toEqual({ component: "part-3" });
    expect(facets()).toHaveTextContent("Not applied: your access here does not include these fields' class.");
    const masked = screen.getByRole("list", { name: "Filters on masked fields" });
    expect(within(masked).getByText("customer: masked")).toBeInTheDocument();

    await user.click(within(facets()).getByText("More fields"));
    expect(screen.queryByLabelText("Filter by customer")).toBeNull();
    await user.click(screen.getByRole("button", { name: "Count customer" }));
    await waitFor(() => expect(sent().facet_counts).toEqual(["severity", "customer"]));
    const values = await screen.findByRole("list", { name: "Values of customer" });
    expect(within(values).queryByRole("button")).toBeNull();
    expect(within(values).getByText("masked, 4")).toBeInTheDocument();
    expect(facets()).toHaveTextContent("values masked: your access does not include this field's class");
    expect(sent().facets).toEqual({ component: "part-3" });

    await user.click(within(masked).getByRole("button", { name: "Remove customer masked" }));
    expect(new URLSearchParams(window.location.search).get("passage_facets")).toBe("component:part-3");
    expect(screen.queryByRole("list", { name: "Filters on masked fields" })).toBeNull();
    expect(await axeViolations(document.body)).toEqual([]);
  });

  // Fails when a pick of an uncounted field that its control does not show (a value of a
  // number field, a bound of a text one, a second value) is sent unseen.
  it("lists an uncounted field's picks that its control does not show, each removable", async () => {
    history.replaceState(null, "", "/?passage_facets=points:5,home_page:a.example.com,home_page:b.example.com");
    answers();
    const user = await find();
    await waitFor(() => expect(sent().facets).toEqual({ points: "5", home_page: ["a.example.com", "b.example.com"] }));
    await user.click(within(facets()).getByText("More fields"));
    expect(screen.getByLabelText("points from")).toHaveValue(null);
    const points = screen.getByRole("list", { name: "Other filters on points" });
    expect(within(points).getByText("5")).toBeInTheDocument();
    expect(screen.getByLabelText("Filter by home_page")).toHaveValue("a.example.com");
    const pages = screen.getByRole("list", { name: "Other filters on home_page" });
    await user.click(within(pages).getByRole("button", { name: "Remove home_page b.example.com" }));
    await user.click(within(points).getByRole("button", { name: "Remove points 5" }));
    await waitFor(() => expect(sent().facets).toEqual({ home_page: "a.example.com" }));
  });

  // Fails when the fields could not be read and the picks the search still sends cannot be
  // seen or taken out.
  it("lists every pick when the fields could not be read", async () => {
    history.replaceState(null, "", "/?passage_facets=ticket:T-1");
    vi.mocked(listKnowledgeSources).mockRejectedValue(
      new ApiError({ status: 503, code: "UNAVAILABLE", message: "down" }),
    );
    render(<LibraryPassages identity={identity} navEnabled onHitsShown={vi.fn()} onOpen={vi.fn()} />);
    const user = userEvent.setup();
    await screen.findByText("Couldn't load facets");
    const held = screen.getByRole("list", { name: "Facet filters" });
    await user.click(within(held).getByRole("button", { name: "Remove ticket T-1" }));
    expect(new URLSearchParams(window.location.search).get("passage_facets")).toBeNull();
  });

  // Fails when a later page asks the counts again, which no ranking moves, or drops the
  // first page's counts from the panel.
  it("asks no counts for a later page and keeps the first page's", async () => {
    answers({ results: Array.from({ length: 10 }, (_, i) => ({ ...HIT, chunk_idx: i })) });
    const user = await find();
    await screen.findByRole("list", { name: "Values of component" });
    expect(sent().facet_counts).toEqual(["component", "severity"]);
    answers({ results: Array.from({ length: 20 }, (_, i) => ({ ...HIT, chunk_idx: i })), facet_counts: undefined });
    await user.click(screen.getByRole("button", { name: "Show more" }));
    await waitFor(() => expect(vi.mocked(searchKnowledge).mock.calls.at(-1)?.[2]).toBe(20));
    expect(sent().facet_counts).toBeUndefined();
    const passages = () => within(screen.getByRole("list", { name: "Passages found" })).getAllByRole("listitem");
    await waitFor(() => expect(passages()).toHaveLength(20));
    const values = screen.getByRole("list", { name: "Values of component" });
    expect(within(values).getByRole("button", { name: "part-0, 20" })).toBeInTheDocument();
  });

  // Fails when a person field is counted before it is turned on, a refused person grouping
  // is not searched again without the person field, the place where grouping is off and the
  // count it stopped are not announced, the field stays countable, or a second refusal
  // searches again instead of showing the error.
  it("counts no person field once a namespace refuses person grouping", async () => {
    declares({ facet_fields: [{ field: "assignee", types: ["person"] }, ...DECLARED] });
    const refusal = new ApiError({
      status: 422,
      code: "VALIDATION_FAILED",
      message: "grouping by the person facet 'assignee' is denied in 'ns2'",
      detail: { reason: "person_grouping_denied", fields: ["assignee"], denied_in: ["ns2"] },
    });
    answers();
    const user = await find();
    await screen.findByRole("list", { name: "Values of component" });
    expect(sent(0).facet_counts).toEqual(["component", "severity"]);
    vi.mocked(searchKnowledge).mockRejectedValueOnce(refusal);
    const asked = vi.mocked(searchKnowledge).mock.calls.length;
    await user.click(within(facets()).getByText("More fields"));
    await user.click(screen.getByRole("button", { name: "Count assignee" }));
    await waitFor(() => expect(facets()).toHaveTextContent("Person grouping is off in ns2"));
    const said = within(facets()).getByText("Person grouping is off in ns2; stopped counting assignee");
    expect(said).toHaveAttribute("role", "status");
    expect(sent(asked).facet_counts).toEqual(["severity", "assignee"]);
    await waitFor(() => expect(sent().facet_counts).toEqual(["severity"]));
    expect(screen.getByLabelText("Filter by assignee")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Count assignee" })).toBeNull();

    // A refusal that changes nothing counted is the error it is.
    const calls = vi.mocked(searchKnowledge).mock.calls.length;
    vi.mocked(searchKnowledge).mockRejectedValueOnce(refusal);
    await user.click(screen.getByRole("button", { name: "Find" }));
    await screen.findByText(/denied in 'ns2'/);
    expect(vi.mocked(searchKnowledge).mock.calls.length).toBe(calls + 1);
  });

  // Fails when the place's setting is read where no field holds people, or a place that
  // denies person grouping itself offers a person count, sends one or does not say so.
  it("offers no person count where the place denies person grouping", async () => {
    answers();
    await find();
    await waitFor(() => expect(vi.mocked(searchKnowledge)).toHaveBeenCalled());
    expect(getNamespace).not.toHaveBeenCalled();

    cleanup();
    declares({ facet_fields: [{ field: "assignee", types: ["person"] }, ...DECLARED] });
    vi.mocked(getNamespace).mockResolvedValue({ namespace: "docs", facet_person_grouping: "deny" } as NamespaceInfo);
    const user = await find();
    expect(getNamespace).toHaveBeenCalledWith(identity, expect.anything());
    await waitFor(() => expect(sent().facet_counts).toEqual(["component", "severity"]));
    expect(facets()).toHaveTextContent("Person grouping is off in docs");
    await user.click(within(facets()).getByText("More fields"));
    expect(screen.getByLabelText("Filter by assignee")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Count assignee" })).toBeNull();
  });

  // Fails when a server that counts nothing is asked for counts.
  it("asks no counts of a server that counts none", async () => {
    declares({ facet_count_fields_max: undefined });
    answers();
    const user = await find();
    await waitFor(() => expect(vi.mocked(searchKnowledge)).toHaveBeenCalled());
    expect(sent().facet_counts).toBeUndefined();
    await user.click(within(facets()).getByText("More fields"));
    expect(screen.getByLabelText("Filter by component")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /^Count / })).toBeNull();
  });
});

function coverageWith(state: string, reason: string): KnowledgeSearchResult["coverage"] {
  return {
    clock: "",
    known_as_of: "",
    namespace: "docs",
    complete: false,
    gaps: [],
    summary: "",
    legs: [{ leg: "facet_counts", state, reason }],
  };
}
