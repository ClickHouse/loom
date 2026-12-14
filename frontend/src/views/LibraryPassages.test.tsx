/**
 * The passage panel (its toggle is the Library's, tested with the page): a query runs
 * `knowledge.search` in the namespace shown, each hit is cited by revision and place and
 * opens its document, Show more asks for more until a read adds none, and no match and a
 * failure each say so.
 */
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";

vi.mock("../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api")>()),
  searchKnowledge: vi.fn(),
}));
// The panel's read of the place's sources, for its live sources control: none here
// (LibraryPassages.live.test.tsx holds the control's tests).
vi.mock("../api/knowledgeSources", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api/knowledgeSources")>()),
  listKnowledgeSources: async () => ({ sources: [], enabled: false }),
}));
import { type KnowledgeHit, type KnowledgeSearchResult, passageFilterFields, searchKnowledge } from "../api";
import { dayBound } from "../components/DateRange";
import { ApiError } from "../lib/errors";
import { navigationHref, useStore } from "../lib/state";
import { axeViolations } from "../test/axe";
import { must } from "../test/must";
import { PASSAGE_FILTER_KEYS } from "./LibraryPassageFilters";
import { LibraryPassages } from "./LibraryPassages";
// Loaded with the file: the control imports the dialog on its first press, and a test's
// time bound is not for that first load.
import "../flows/ReportProblemDialog";

const identity = { org: "o", namespace: "docs" };
/** A hit's open button, by its name: the row holds "Report a problem…" beside it. */
const OPENS = /^Open /;
/** Every hit's open button, in order, by the mark the row keys find it by: naming a
 *  hundred buttons costs seconds. */
const openButtons = () => [
  ...screen.getByRole("list", { name: "Passages found" }).querySelectorAll<HTMLElement>("[data-row-open]"),
];

const HIT: KnowledgeHit = {
  source_uri: "repo://handbook/retention.pdf",
  chunk_idx: 4,
  content: "Raw events are kept for 30 days and then dropped by the TTL.",
  section: "Retention > Events",
  score: 0.8,
  revision: 3,
  format: "pdf",
  block_type: "paragraph",
  locator: { page_start: 7, page_end: 7 },
  keys_matched: [],
};

// A passage of a copy a source's worker uploaded, and where the copy came from.
const SYNCED = {
  name: "notes",
  document_id: "page-1",
  synced_at: "",
  uploaded_by: "sa:fleet:scout",
};
const IMPORTED: KnowledgeHit = {
  source_uri: `source-doc:00000000-0000-0000-0000-00000000000a:${"9f".repeat(32)}`,
  chunk_idx: 0,
  content: "The marrowgate sluice opens two hours before the spring tide.",
  section: "",
  score: 0.9,
  revision: 2,
  format: "",
  keys_matched: [],
  title: "Tide tables",
};

async function openAndFind(
  query: string,
  onOpen = vi.fn(),
  onHitsShown = vi.fn(),
  more: Partial<Parameters<typeof LibraryPassages>[0]> = {},
) {
  // Inside the page's main landmark, as the Library renders it.
  render(
    <main>
      <LibraryPassages identity={identity} navEnabled onHitsShown={onHitsShown} onOpen={onOpen} {...more} />
    </main>,
  );
  const user = userEvent.setup();
  await user.type(screen.getByLabelText("Passage to find"), query);
  await user.click(screen.getByRole("button", { name: "Find" }));
  return { user, onOpen, onHitsShown };
}

/** The filters the search numbered `call` (the last by default) sent, by the op's field names. */
const sentFields = (call = -1) =>
  passageFilterFields(vi.mocked(searchKnowledge).mock.calls.at(call)?.[3]?.filters ?? {});
const filterRow = () => screen.getByRole("group", { name: "Passage filters" });
/** Type a day into one field of the row's date range. */
const setDay = (name: "From" | "To", day: string) =>
  fireEvent.change(within(filterRow()).getByLabelText(name), { target: { value: day } });
const refusal = (code: string, message: string) => new ApiError({ status: 422, code, message });
const page = (n: number, from = 0) => Array.from({ length: n }, (_, i) => ({ ...HIT, chunk_idx: from + i }));

describe("LibraryPassages", () => {
  afterEach(() => {
    cleanup();
    vi.resetAllMocks();
    vi.unstubAllGlobals();
    useStore.setState({ whoami: null, identity: null, myNamespaces: null });
    // The filter row keeps its state in the address.
    history.replaceState(null, "", "/");
  });

  // Fails when a bound or the exact text goes under another name, when a day is sent as
  // typed instead of as the instant it starts or ends, or when the row is not in the address.
  it("a date range and an exact text are sent as since, until and contains", async () => {
    vi.mocked(searchKnowledge).mockResolvedValue({ results: [HIT] });
    const { user } = await openAndFind("events");
    await screen.findByRole("list", { name: "Passages found" });
    expect(sentFields()).toEqual({});
    setDay("From", "2026-03-01");
    setDay("To", "2026-03-31");
    await user.click(within(filterRow()).getByRole("radio", { name: "Words" }));
    await user.type(within(filterRow()).getByLabelText("Exact text"), "ERR-4012");
    await waitFor(() =>
      expect(sentFields()).toEqual({
        since: dayBound("2026-03-01"),
        until: dayBound("2026-03-31", true),
        search_mode: "lexical",
        contains: "ERR-4012",
      }),
    );
    // The first and the last instant of the two local days.
    expect(sentFields().since).toBe(new Date(2026, 2, 1).toISOString());
    expect(sentFields().until).toBe(new Date(2026, 2, 31, 23, 59, 59, 999).toISOString());
    expect(within(filterRow()).getByLabelText("Exact text")).toHaveAttribute("maxlength", "200");
    const address = new URLSearchParams(window.location.search);
    expect(Object.fromEntries(address)).toEqual({
      passage_from: "2026-03-01",
      passage_to: "2026-03-31",
      passage_mode: "words",
      passage_text: "ERR-4012",
    });
    // A navigation to the Library keeps every key of the row: a key the page does not own
    // is dropped from its address at boot.
    const keys = Object.values(PASSAGE_FILTER_KEYS);
    history.replaceState(null, "", `/?${keys.map((key) => `${key}=x`).join("&")}&other=x`);
    const kept = [...new URLSearchParams(navigationHref("knowledge").split("?")[1]).keys()];
    expect(kept.filter((key) => key !== "namespace")).toEqual(keys);
    history.replaceState(null, "", `/?${address}`);
    // A reload reads the row back from the address.
    cleanup();
    render(<LibraryPassages identity={identity} navEnabled onHitsShown={vi.fn()} onOpen={vi.fn()} />);
    expect(within(filterRow()).getByLabelText("From")).toHaveValue("2026-03-01");
    expect(within(filterRow()).getByLabelText("Exact text")).toHaveValue("ERR-4012");
  });

  // Fails when the tags chosen in the list are sent with the switch off, or as any one of
  // them, or when the switch can be set with no tag chosen.
  it("All of these tags sends the tags chosen with tags_every, and waits for a tag", async () => {
    vi.mocked(searchKnowledge).mockResolvedValue({ results: [HIT] });
    const { user } = await openAndFind("events");
    await screen.findByRole("list", { name: "Passages found" });
    expect(within(filterRow()).getByRole("switch", { name: "All of these tags" })).toBeDisabled();
    cleanup();
    await openAndFind("events", vi.fn(), vi.fn(), { tags: ["billing", "specs"] });
    await screen.findByRole("list", { name: "Passages found" });
    expect(sentFields()).toEqual({});
    const every = within(filterRow()).getByRole("switch", { name: "All of these tags" });
    expect(every).toHaveAccessibleDescription("billing, specs");
    await user.click(every);
    await waitFor(() => expect(sentFields()).toEqual({ tags: ["billing", "specs"], tags_every: true }));
    expect(screen.getByText(/^Searches the documents in this library that carry every tag chosen\./)).toBeVisible();
  });

  // Fails when the order by date is offered in a mode with a vector leg, which the server
  // refuses, or at a record time, which takes no order by date.
  it("the order control shows only in word mode", async () => {
    const user = userEvent.setup();
    const panel = (knownAsOf: string | null = null) => (
      <main>
        <LibraryPassages identity={identity} navEnabled onHitsShown={vi.fn()} onOpen={vi.fn()} knownAsOf={knownAsOf} />
      </main>
    );
    const { rerender } = render(panel());
    const row = within(filterRow());
    expect(row.getByRole("radio", { name: "Meaning and words" })).toBeChecked();
    expect(row.queryByRole("radiogroup", { name: "Order" })).toBeNull();
    expect(row.queryByRole("switch", { name: "All words" })).toBeNull();
    expect(row.queryByLabelText("Exact text")).toBeNull();
    await user.click(row.getByRole("radio", { name: "Words" }));
    const order = within(row.getByRole("radiogroup", { name: "Order" }));
    expect(order.getByRole("radio", { name: "Most relevant" })).toBeChecked();
    expect(order.getByRole("radio", { name: "Newest at the source" })).not.toBeChecked();
    expect(row.getByRole("switch", { name: "All words" })).toBeInTheDocument();
    expect(row.getByLabelText("Exact text")).toBeInTheDocument();
    expect(await axeViolations(document.body)).toEqual([]);
    rerender(panel("2026-01-01T00:00:00Z"));
    expect(row.queryByRole("radiogroup", { name: "Order" })).toBeNull();
    rerender(panel());
    await user.click(row.getByRole("radio", { name: "Meaning and words" }));
    expect(row.queryByRole("radiogroup", { name: "Order" })).toBeNull();
  });

  // Fails when the order chosen in word mode is still sent after the mode is left.
  it("sends the order, every word and the exact text in word mode alone", async () => {
    vi.mocked(searchKnowledge).mockResolvedValue({ results: [HIT], next_cursor: null });
    const { user } = await openAndFind("events");
    await screen.findByRole("list", { name: "Passages found" });
    await user.click(within(filterRow()).getByRole("radio", { name: "Words" }));
    await user.click(within(filterRow()).getByRole("radio", { name: "Newest at the source" }));
    await user.click(within(filterRow()).getByRole("switch", { name: "All words" }));
    await waitFor(() => expect(sentFields()).toEqual({ search_mode: "lexical", order: "recent", match: "all" }));
    await waitFor(() => expect(screen.getByRole("status")).toHaveTextContent(/^1 passage, newest first$/));
    await user.click(within(filterRow()).getByRole("radio", { name: "Meaning and words" }));
    await waitFor(() => expect(sentFields()).toEqual({}));
  });

  // Fails when a refusal the server words for one control shows as the panel's general
  // failure, or under another control.
  it("a refusal is shown under the control its code names", async () => {
    vi.mocked(searchKnowledge).mockResolvedValueOnce({ results: [HIT] });
    const { user } = await openAndFind("events");
    await screen.findByRole("list", { name: "Passages found" });
    const find = () => user.click(screen.getByRole("button", { name: "Find" }));

    await user.click(within(filterRow()).getByRole("radio", { name: "Words" }));
    await waitFor(() => expect(sentFields()).toEqual({ search_mode: "lexical" }));
    vi.mocked(searchKnowledge).mockRejectedValue(
      refusal("ORDER_RECENT_NEEDS_A_WORD", "Put a word to match in the query"),
    );
    await user.click(within(filterRow()).getByRole("radio", { name: "Newest at the source" }));
    const order = await within(filterRow()).findByRole("radiogroup", {
      description: "Put a word to match in the query.",
    });
    expect(order).toHaveAccessibleName("Order");
    // The hits it would have replaced stay, and the panel raises no general failure.
    expect(screen.getByRole("list", { name: "Passages found" })).toBeInTheDocument();
    expect(screen.queryByText(/Not accepted/)).toBeNull();

    vi.mocked(searchKnowledge).mockRejectedValue(refusal("ORDER_RECENT_NEEDS_LEXICAL", "Set search_mode to lexical"));
    await find();
    await within(filterRow()).findByRole("radiogroup", { description: "Set search_mode to lexical." });

    vi.mocked(searchKnowledge).mockRejectedValue(refusal("DATE_RANGE_EMPTY", "until is earlier than since"));
    await find();
    const range = within(within(filterRow()).getByRole("group", { name: "Dates searched" }));
    expect(await range.findByRole("alert")).toHaveTextContent("until is earlier than since.");
    expect(range.getByLabelText("To")).toHaveAccessibleDescription("until is earlier than since.");
    expect(await axeViolations(document.body)).toEqual([]);
    expect(within(filterRow()).getByRole("radiogroup", { name: "Order" })).not.toHaveAccessibleDescription();

    vi.mocked(searchKnowledge).mockRejectedValue(refusal("TOO_MANY_TOKENS", "Shorten the query to 32 words"));
    await find();
    await waitFor(() =>
      expect(screen.getByLabelText("Passage to find")).toHaveAccessibleDescription(/Shorten the query to 32 words\.$/),
    );
    expect(range.queryByRole("alert")).toBeNull();

    // Any other failure is the panel's own line.
    vi.mocked(searchKnowledge).mockRejectedValue(
      new ApiError({ status: 422, code: "VALIDATION_FAILED", message: "no" }),
    );
    await find();
    await waitFor(() => expect(screen.getByRole("alert")).toHaveTextContent("Not accepted: no."));
    expect(screen.getByLabelText("Passage to find")).not.toHaveAccessibleDescription(/Shorten/);
  });

  // Fails when a filter that matched nothing reads as a search that found nothing, or when
  // clearing leaves a filter in the address or in the next search.
  it("filtered-empty offers to clear the filters", async () => {
    vi.mocked(searchKnowledge).mockResolvedValueOnce({ results: [] });
    const { user } = await openAndFind("events");
    await waitFor(() => expect(screen.getByRole("status")).toHaveTextContent("No passage answers that."));
    // No filter is on: there is none to clear.
    expect(screen.queryByRole("button", { name: "Clear filters" })).toBeNull();

    vi.mocked(searchKnowledge).mockResolvedValueOnce({ results: [] });
    setDay("From", "2026-03-01");
    await waitFor(() => expect(screen.getByRole("status")).toHaveTextContent(/^No passage matches these filters\.$/));
    vi.mocked(searchKnowledge).mockResolvedValueOnce({ results: [HIT] });
    await user.click(screen.getByRole("button", { name: "Clear filters" }));
    await screen.findByRole("list", { name: "Passages found" });
    expect(sentFields()).toEqual({});
    expect(window.location.search).toBe("");
    expect(within(filterRow()).getByLabelText("From")).toHaveValue("");
    expect(screen.queryByRole("button", { name: "Clear filters" })).toBeNull();
    expect(document.activeElement).toBe(screen.getByLabelText("Passage to find"));
  });

  // Fails when hits a server did not filter show as the filtered ones, or offer more.
  it("an answer that ignored a filter says so and offers no more", async () => {
    vi.mocked(searchKnowledge).mockResolvedValueOnce({ results: page(10) });
    await openAndFind("events");
    await screen.findByRole("button", { name: "Show more" });
    expect(screen.queryByText("Not every filter was applied. Search again.")).toBeNull();
    // A field the dashboard did not send is not a filter left out.
    vi.mocked(searchKnowledge).mockResolvedValueOnce({ results: page(10), ignored_args: ["since", "consumer"] });
    setDay("From", "2026-03-01");
    expect(await screen.findByText("Not every filter was applied. Search again.")).toBeVisible();
    expect(screen.queryByRole("button", { name: "Show more" })).toBeNull();
    expect(screen.getByRole("list", { name: "Passages found" })).toBeInTheDocument();
    vi.mocked(searchKnowledge).mockResolvedValueOnce({ results: page(10), ignored_args: ["consumer"] });
    setDay("To", "2026-03-31");
    await waitFor(() => expect(screen.queryByText("Not every filter was applied. Search again.")).toBeNull());
    expect(screen.getByRole("button", { name: "Show more" })).toBeInTheDocument();
  });

  // Fails when a page by date is asked for as a larger first page, replaces the hits it
  // follows, or when a cursor made for other filters is sent after a filter changed.
  it("show more sends the cursor and a filter change drops it", async () => {
    vi.mocked(searchKnowledge).mockResolvedValue({ results: page(10), next_cursor: "c-1" });
    history.replaceState(null, "", "/?passage_mode=words&passage_order=recent");
    const { user } = await openAndFind("events");
    await waitFor(() => expect(screen.getByRole("status")).toHaveTextContent(/^10 passages, newest first$/));
    expect(sentFields()).toEqual({ search_mode: "lexical", order: "recent" });

    // While the page loads the button takes no second press.
    let land: (found: KnowledgeSearchResult) => void = () => {};
    vi.mocked(searchKnowledge).mockReturnValueOnce(new Promise((resolve) => (land = resolve)));
    await user.click(screen.getByRole("button", { name: "Show more" }));
    expect(vi.mocked(searchKnowledge).mock.calls.at(-1)?.slice(1, 3)).toEqual(["events", 10]);
    expect(sentFields()).toEqual({ search_mode: "lexical", order: "recent", cursor: "c-1" });
    expect(screen.getByRole("button", { name: "Show more" })).toHaveAttribute("aria-disabled", "true");
    const calls = vi.mocked(searchKnowledge).mock.calls.length;
    await user.click(screen.getByRole("button", { name: "Show more" }));
    expect(vi.mocked(searchKnowledge).mock.calls).toHaveLength(calls);
    await act(async () => land({ results: page(10, 10), next_cursor: "c-2" }));
    await waitFor(() => expect(screen.getByRole("status")).toHaveTextContent(/^20 passages, newest first$/));

    // A cursor the server says was made for other filters: the list starts again.
    vi.mocked(searchKnowledge)
      .mockRejectedValueOnce(refusal("CURSOR_FILTERS_CHANGED", "The cursor was issued for other filters"))
      .mockResolvedValueOnce({ results: page(10), next_cursor: "c-1" });
    await user.click(screen.getByRole("button", { name: "Show more" }));
    await waitFor(() => expect(screen.getByRole("status")).toHaveTextContent(/^10 passages, newest first$/));
    expect(sentFields(-2)).toMatchObject({ cursor: "c-2" });
    expect(sentFields()).toEqual({ search_mode: "lexical", order: "recent" });
    expect(screen.queryByRole("alert")).toBeNull();

    // A filter change reads the first page of the new filters; its last page offers no more.
    vi.mocked(searchKnowledge).mockResolvedValueOnce({ results: [HIT], next_cursor: null });
    await user.click(within(filterRow()).getByRole("switch", { name: "All words" }));
    await waitFor(() => expect(screen.getByRole("status")).toHaveTextContent(/^1 passage, newest first$/));
    expect(sentFields()).toEqual({ search_mode: "lexical", order: "recent", match: "all" });
    expect(screen.queryByRole("button", { name: "Show more" })).toBeNull();
  });

  // Fails when the late answer of the first request replaces the newer one.
  it("a slow first page followed by a filter change shows only the second answer", async () => {
    const lands: Array<(found: KnowledgeSearchResult) => void> = [];
    vi.mocked(searchKnowledge).mockImplementation(() => new Promise((resolve) => lands.push(resolve)));
    await openAndFind("events");
    expect(lands).toHaveLength(1);
    setDay("From", "2026-03-01");
    await waitFor(() => expect(lands).toHaveLength(2));
    expect(sentFields()).toEqual({ since: dayBound("2026-03-01") });
    const first = { ...HIT, source_uri: "docs/any-date.md", title: "Any date" };
    const second = { ...HIT, source_uri: "docs/march.md", title: "March only" };
    await act(async () => lands[1]({ results: [second] }));
    await act(async () => lands[0]({ results: [first, second] }));
    const rows = within(await screen.findByRole("list", { name: "Passages found" })).getAllByRole("listitem");
    expect(rows).toHaveLength(1);
    expect(rows[0]).toHaveTextContent("March only");
    expect(screen.queryByText("Any date")).toBeNull();
    expect(screen.getByRole("list", { name: "Passages found" })).not.toHaveAttribute("aria-busy");
  });

  // Fails when the first request's answer lands between the filter change and the next
  // search and shows as the answer to the filters on screen.
  it("drops the answer on its way as soon as a filter changes", async () => {
    const lands: Array<(found: KnowledgeSearchResult) => void> = [];
    vi.mocked(searchKnowledge).mockImplementation(() => new Promise((resolve) => lands.push(resolve)));
    await openAndFind("events");
    setDay("From", "2026-03-01");
    await act(async () => lands[0]({ results: [HIT] }));
    expect(screen.queryByRole("list", { name: "Passages found" })).toBeNull();
    await waitFor(() => expect(lands).toHaveLength(2));
  });

  // Fails when the search a filter change waits for runs with the places of the render it
  // was asked in: the old places' hits then show under the new places' name.
  it("a filter change searches the places on screen when they change before it runs", async () => {
    vi.mocked(searchKnowledge).mockResolvedValue({ results: [HIT] });
    const props = {
      navEnabled: true,
      onHitsShown: vi.fn(),
      onOpen: vi.fn(),
      everywhere: true,
      placeLabel: (n: string) => n,
    };
    const { rerender } = render(
      <LibraryPassages {...props} identity={{ org: "o", namespace: "a" }} namespaces={["c"]} />,
    );
    const user = userEvent.setup();
    await user.type(screen.getByLabelText("Passage to find"), "events");
    await user.click(screen.getByRole("button", { name: "Find" }));
    await screen.findByRole("list", { name: "Passages found" });
    setDay("From", "2026-03-01");
    rerender(<LibraryPassages {...props} identity={{ org: "o", namespace: "a" }} namespaces={["b", "c"]} />);
    // The places' own search, then the filter change's.
    await waitFor(() => expect(searchKnowledge).toHaveBeenCalledTimes(3));
    expect(vi.mocked(searchKnowledge).mock.calls.at(-1)?.[3]?.namespaces).toEqual(["b", "c"]);
    expect(sentFields()).toEqual({ since: dayBound("2026-03-01") });
    await waitFor(() => expect(screen.getByRole("list", { name: "Passages found" })).not.toHaveAttribute("aria-busy"));
  });

  // Fails when that search runs with a render in which the places were still being read: it
  // then waits for places that have arrived, and the panel stays busy.
  it("a filter change searches once the places it waited for have arrived", async () => {
    vi.mocked(searchKnowledge).mockResolvedValue({ results: [HIT] });
    const props = { identity, navEnabled: true, onHitsShown: vi.fn(), onOpen: vi.fn() };
    const { rerender } = render(<LibraryPassages {...props} />);
    const user = userEvent.setup();
    await user.type(screen.getByLabelText("Passage to find"), "events");
    await user.click(screen.getByRole("button", { name: "Find" }));
    await screen.findByRole("list", { name: "Passages found" });
    rerender(<LibraryPassages {...props} waiting />);
    setDay("From", "2026-03-01");
    rerender(<LibraryPassages {...props} />);
    await waitFor(() => expect(sentFields()).toEqual({ since: dayBound("2026-03-01") }));
    // Past the wait the filter change's own search starts in.
    await act(() => new Promise((done) => setTimeout(done, 300)));
    expect(await screen.findByRole("list", { name: "Passages found" })).not.toHaveAttribute("aria-busy");
  });

  it("drops the hits of other places as soon as it searches new places, and keeps none on a failure", async () => {
    vi.mocked(searchKnowledge).mockResolvedValueOnce({ results: [{ ...HIT, namespace: "a" }] });
    const props = {
      navEnabled: true,
      onHitsShown: vi.fn(),
      onOpen: vi.fn(),
      everywhere: true,
      placeLabel: (n: string) => n,
    };
    const { rerender } = render(
      <LibraryPassages {...props} identity={{ org: "o", namespace: "a" }} namespaces={["c"]} />,
    );
    const user = userEvent.setup();
    await user.type(screen.getByLabelText("Passage to find"), "events");
    await user.click(screen.getByRole("button", { name: "Find" }));
    await screen.findByRole("list", { name: "Passages found" });
    // A place comes back (Read again): the places change directly, with no wait between.
    let fail: (e: unknown) => void = () => {};
    vi.mocked(searchKnowledge).mockImplementationOnce(
      () =>
        new Promise((_resolve, reject) => {
          fail = reject;
        }),
    );
    rerender(<LibraryPassages {...props} identity={{ org: "o", namespace: "a" }} namespaces={["b", "c"]} />);
    await waitFor(() => expect(searchKnowledge).toHaveBeenCalledTimes(2));
    expect(screen.queryByRole("list", { name: "Passages found" })).toBeNull();
    expect(screen.getByText(/in 3 places/)).toBeInTheDocument();
    fail(new TypeError("Failed to fetch"));
    expect(await screen.findByRole("alert")).toBeInTheDocument();
    expect(screen.queryByRole("list", { name: "Passages found" })).toBeNull();
  });

  it("says what it searches, tied to its field", () => {
    render(<LibraryPassages identity={identity} navEnabled onHitsShown={vi.fn()} onOpen={vi.fn()} />);
    expect(screen.getByLabelText("Passage to find")).toHaveAccessibleDescription(/whatever the tag filter/);
    // Opened from a toolbar that stays put as the list scrolls: the field takes the focus.
    expect(document.activeElement).toBe(screen.getByLabelText("Passage to find"));
    expect(screen.getByRole("status")).toBeEmptyDOMElement();
  });

  it("claims no places searched while the places could not be read", () => {
    render(
      <LibraryPassages
        identity={identity}
        everywhere
        unavailable="The places to search could not be read."
        navEnabled
        onHitsShown={vi.fn()}
        onOpen={vi.fn()}
      />,
    );
    expect(screen.getByLabelText("Passage to find")).toHaveAccessibleDescription(
      "Each passage is cited by the revision it was read from and its place.",
    );
  });

  it("cites each hit by revision and place, and opens its document", async () => {
    vi.mocked(searchKnowledge).mockResolvedValue({
      results: [
        HIT,
        {
          ...HIT,
          source_uri: "repo://conf/limits.toml",
          chunk_idx: 0,
          format: "toml",
          revision: 1,
          section: "",
          locator: { line_start: 3, line_end: 4, key_path: "retention.days" },
          keys_matched: ["retention.days"],
        },
      ],
    });
    const { user, onOpen, onHitsShown } = await openAndFind("how long are events kept");
    const list = await screen.findByRole("list", { name: "Passages found" });
    expect(vi.mocked(searchKnowledge).mock.calls[0].slice(0, 2)).toEqual([identity, "how long are events kept"]);
    // The op keeps one hit per section, so even a short answer may have more behind it.
    expect(screen.getByRole("status")).toHaveTextContent("The best 2 passages");
    // The list below hands its row keys over while hits show.
    expect(onHitsShown).toHaveBeenLastCalledWith(true);
    const [first, second] = within(list).getAllByRole("listitem");
    expect(first).toHaveTextContent("retention.pdf");
    expect(first).toHaveTextContent("repo://handbook/retention.pdf");
    expect(first).toHaveTextContent("Retention > Events");
    expect(first).toHaveTextContent("revision 3, page 7");
    expect(first).toHaveTextContent("Raw events are kept for 30 days");
    expect(second).toHaveTextContent("revision 1, key retention.days");
    expect(await axeViolations(document.body)).toEqual([]);
    expect(within(second).getByRole("button", { name: OPENS })).toHaveAccessibleName(
      // The matched key is the one the citation names: said once.
      "Open repo://conf/limits.toml, revision 1, key retention.days",
    );
    expect(within(first).getByRole("button", { name: OPENS })).toHaveAccessibleName(
      "Open repo://handbook/retention.pdf, Retention > Events, revision 3, page 7",
    );
    expect(within(first).getByRole("button", { name: OPENS })).toHaveAccessibleDescription(
      /Raw events are kept for 30 days/,
    );
    await user.click(within(first).getByRole("button", { name: OPENS }));
    expect(onOpen).toHaveBeenCalledWith("repo://handbook/retention.pdf", undefined);
    // Gone (folded, or another place), the hits no longer show and the list below takes its
    // keys back.
    cleanup();
    expect(onHitsShown).toHaveBeenLastCalledWith(false);
  });

  it("says a full page is the best passages, not all of them", async () => {
    vi.mocked(searchKnowledge).mockResolvedValue({
      results: Array.from({ length: 10 }, (_, i) => ({ ...HIT, chunk_idx: i })),
    });
    await openAndFind("events");
    await waitFor(() => expect(screen.getByRole("status")).toHaveTextContent("The best 10 passages"));
  });

  it("says the best passage, not the best 1 passage, for a single hit", async () => {
    vi.mocked(searchKnowledge).mockResolvedValue({ results: [HIT] });
    await openAndFind("events");
    await waitFor(() => expect(screen.getByRole("status")).toHaveTextContent(/^The best passage$/));
  });

  it("shows more, ten at a time, for the query searched, until a read adds none", async () => {
    const page = (n: number) => Array.from({ length: n }, (_, i) => ({ ...HIT, chunk_idx: i }));
    // Six for ten: sections folded, more may be left.
    vi.mocked(searchKnowledge)
      .mockResolvedValueOnce({ results: page(6) })
      .mockResolvedValueOnce({ results: page(14) })
      .mockResolvedValueOnce({ results: page(14) });
    const { user } = await openAndFind("events");
    await waitFor(() => expect(screen.getByRole("status")).toHaveTextContent("The best 6 passages"));
    // Text typed since does not change what "Show more" asks.
    await user.type(screen.getByLabelText("Passage to find"), " and more");
    await user.click(screen.getByRole("button", { name: "Show more" }));
    await waitFor(() => expect(screen.getByRole("status")).toHaveTextContent("The best 14 passages"));
    expect(vi.mocked(searchKnowledge).mock.calls[1].slice(1, 3)).toEqual(["events", 20]);
    // Asking for thirty adds nothing: that is all of them. The button that held the focus
    // is gone, and the focus is on the last hit, the read having added none.
    await user.click(screen.getByRole("button", { name: "Show more" }));
    await waitFor(() => expect(screen.getByRole("status")).toHaveTextContent(/^14 passages$/));
    expect(vi.mocked(searchKnowledge).mock.calls[2].slice(1, 3)).toEqual(["events", 30]);
    expect(screen.queryByRole("button", { name: "Show more" })).toBeNull();
    const rows = openButtons();
    await waitFor(() => expect(document.activeElement).toBe(rows[13]));
  });

  it("stops at the hundred the op lists, still saying they are the best, not all", async () => {
    const page = (n: number) => Array.from({ length: n }, (_, i) => ({ ...HIT, chunk_idx: i }));
    vi.mocked(searchKnowledge).mockResolvedValueOnce({ results: page(10) });
    for (let k = 20; k <= 100; k += 10) vi.mocked(searchKnowledge).mockResolvedValueOnce({ results: page(k) });
    const { user } = await openAndFind("events");
    await waitFor(() => expect(screen.getByRole("status")).toHaveTextContent("The best 10 passages"));
    // The panel's own button and status line, found without naming every button of every hit.
    const panel = must(document.getElementById("library-passages"), "the passages panel");
    const showMore = () => must(panel.querySelector<HTMLElement>(":scope > div > button"), "Show more");
    const status = must(panel.querySelector('[role="status"]'), "the status line");
    for (let k = 20; k <= 100; k += 10) {
      expect(showMore()).toHaveAccessibleName("Show more");
      await user.click(showMore());
      await waitFor(() => expect(status).toHaveTextContent(`The best ${k} passages`));
    }
    expect(vi.mocked(searchKnowledge).mock.calls.at(-1)?.[2]).toBe(100);
    expect(screen.queryByRole("button", { name: "Show more" })).toBeNull();
    const rows = openButtons();
    await waitFor(() => expect(document.activeElement).toBe(rows[90]));
  });

  it("keeps the hits on screen when Show more fails", async () => {
    const page = Array.from({ length: 10 }, (_, i) => ({ ...HIT, chunk_idx: i }));
    vi.mocked(searchKnowledge)
      .mockResolvedValueOnce({ results: page })
      .mockRejectedValueOnce(new TypeError("Failed to fetch"));
    const { user } = await openAndFind("events");
    await waitFor(() => expect(screen.getByRole("status")).toHaveTextContent("The best 10 passages"));
    await user.click(screen.getByRole("button", { name: "Show more" }));
    await waitFor(() => expect(screen.getByRole("alert")).toHaveTextContent(/Lost connection to Loom/));
    expect(within(screen.getByRole("list", { name: "Passages found" })).getAllByRole("listitem")).toHaveLength(10);
    expect(screen.getByRole("button", { name: "Show more" })).toBeInTheDocument();
  });

  it("shows a hit from a server older than revisions and locators, uncited", async () => {
    const { revision, format, block_type, locator, keys_matched, ...old } = HIT;
    vi.mocked(searchKnowledge).mockResolvedValue({ results: [old] });
    await openAndFind("events");
    const [row] = within(await screen.findByRole("list", { name: "Passages found" })).getAllByRole("listitem");
    expect(row).toHaveTextContent("retention.pdf");
    expect(row).toHaveTextContent("Raw events are kept for 30 days");
    expect(row).not.toHaveTextContent("revision");
  });

  it("says when no passage answers, and when the search failed", async () => {
    vi.mocked(searchKnowledge).mockResolvedValueOnce({ results: [] });
    const { user } = await openAndFind("nothing like this");
    await waitFor(() => expect(screen.getByRole("status")).toHaveTextContent("No passage answers that."));
    vi.mocked(searchKnowledge).mockRejectedValueOnce(new TypeError("Failed to fetch"));
    await user.click(screen.getByRole("button", { name: "Find" }));
    await waitFor(() => expect(screen.getByRole("alert")).toHaveTextContent(/Lost connection to Loom/));
  });

  it("marks the hits on screen busy while a new search runs", async () => {
    vi.mocked(searchKnowledge).mockResolvedValueOnce({ results: [HIT] });
    const { user } = await openAndFind("events");
    const list = await screen.findByRole("list", { name: "Passages found" });
    expect(list).not.toHaveAttribute("aria-busy");
    vi.mocked(searchKnowledge).mockReturnValueOnce(new Promise(() => {}));
    await user.click(screen.getByRole("button", { name: "Find" }));
    expect(screen.getByRole("list", { name: "Passages found" })).toHaveAttribute("aria-busy", "true");
  });

  it("drops a search still running when the panel goes", async () => {
    let signal: AbortSignal | undefined;
    vi.mocked(searchKnowledge).mockImplementation((_id, _q, _k, opts) => {
      signal = opts?.signal;
      return new Promise(() => {});
    });
    await openAndFind("events");
    expect(signal?.aborted).toBe(false);
    cleanup();
    expect(signal?.aborted).toBe(true);
  });

  it("cuts a long excerpt before a character that does not fit, not inside it", async () => {
    vi.mocked(searchKnowledge).mockResolvedValue({
      results: [{ ...HIT, content: `${"a".repeat(278)}😀 and more after it` }],
    });
    await openAndFind("events");
    const [row] = within(await screen.findByRole("list", { name: "Passages found" })).getAllByRole("listitem");
    // 280 units with the ellipsis: the emoji would take the 279th and 280th, so the cut
    // falls before it rather than inside it.
    expect(row.textContent).toContain(`${"a".repeat(278)}…`);
    expect(row.textContent).not.toMatch(/[\uD800-\uDBFF](?![\uDC00-\uDFFF])/);
  });

  // Fails when an imported passage is named by its address, hides its age, or its link
  // sits inside the row's open button or opens without leaving the referrer behind.
  it("heads an imported passage with its title, says its source and age, and links to the document at the host", async () => {
    const link = "https://pages.example.com/page-1";
    vi.mocked(searchKnowledge).mockResolvedValue({
      results: [
        {
          ...IMPORTED,
          source_link: link,
          synced_from: { ...SYNCED, synced_at: new Date(Date.now() - 3 * 3600 * 1000).toISOString() },
        },
        HIT,
      ],
    });
    const { user, onOpen } = await openAndFind("sluice");
    const [row, plain] = within(await screen.findByRole("list", { name: "Passages found" })).getAllByRole("listitem");
    expect(row).toHaveTextContent("Tide tables");
    expect(row).toHaveTextContent("from notes, checked 3h ago");
    // The address of a copy is a hash: the title stands for it.
    expect(row).not.toHaveTextContent("source-doc:");
    const open = within(row).getByRole("button", { name: OPENS });
    expect(open).toHaveAccessibleName("Open Tide tables, from notes, checked 3h ago, revision 2");
    const current = within(row).getByRole("link", { name: "Source link: Tide tables (opens in a new tab)" });
    expect(current).toHaveAttribute("href", link);
    expect(current).toHaveAttribute("target", "_blank");
    expect(current).toHaveAttribute("rel", "noopener noreferrer");
    expect(open.contains(current)).toBe(false);
    // A passage of a document with no link keeps its address and gets no link.
    expect(plain).toHaveTextContent("repo://handbook/retention.pdf");
    expect(within(plain).queryByRole("link")).toBeNull();
    expect(plain).not.toHaveTextContent("Source date");
    expect(await axeViolations(document.body)).toEqual([]);
    await user.click(open);
    expect(onOpen).toHaveBeenCalledWith(IMPORTED.source_uri, undefined);
  });

  const guided = (source: string) => ({
    next_step: source === "not_syncing" ? "recheck_source" : "validate_lead",
    reasons: [],
    freshness: { source },
  });
  const checked3h = { ...SYNCED, synced_at: new Date(Date.now() - 3 * 3600 * 1000).toISOString() };

  // Fails when a copy whose source stopped syncing reads like one that syncs, in the
  // visible line or in the name a screen reader announces.
  it("says a copy's source is not syncing", async () => {
    vi.mocked(searchKnowledge).mockResolvedValue({
      results: [{ ...IMPORTED, synced_from: checked3h, use_guidance: guided("not_syncing") }],
    });
    await openAndFind("sluice");
    const [row] = within(await screen.findByRole("list", { name: "Passages found" })).getAllByRole("listitem");
    expect(row).toHaveTextContent("from notes, checked 3h ago, source not syncing");
    expect(within(row).getByRole("button", { name: OPENS })).toHaveAccessibleName(
      "Open Tide tables, from notes, checked 3h ago, source not syncing, revision 2",
    );
    expect(await axeViolations(document.body)).toEqual([]);
  });

  // Fails when any other value adds words to the copy line, or a passage that is no copy
  // gets them from its guidance.
  it("adds nothing for a copy whose source is syncing or unknown", async () => {
    vi.mocked(searchKnowledge).mockResolvedValue({
      results: [
        { ...IMPORTED, chunk_idx: 0, synced_from: checked3h, use_guidance: guided("unchanged") },
        { ...IMPORTED, chunk_idx: 1, synced_from: checked3h, use_guidance: guided("unknown") },
        { ...IMPORTED, chunk_idx: 2, synced_from: checked3h, use_guidance: null },
        { ...IMPORTED, chunk_idx: 3, synced_from: checked3h },
        { ...HIT, use_guidance: guided("not_syncing") },
      ],
    });
    await openAndFind("sluice");
    const rows = within(await screen.findByRole("list", { name: "Passages found" })).getAllByRole("listitem");
    expect(rows).toHaveLength(5);
    for (const row of rows.slice(0, 4)) {
      expect(row).toHaveTextContent("from notes, checked 3h ago");
      expect(within(row).getByRole("button", { name: OPENS })).toHaveAccessibleName(
        "Open Tide tables, from notes, checked 3h ago, revision 2",
      );
    }
    for (const row of rows) expect(row).not.toHaveTextContent("not syncing");
  });

  // Fails when a title or a source name reaches the page as markup, or a stored link the
  // check refuses becomes an href.
  it("shows an imported passage's title and source as text, and no link for one that is not https", async () => {
    const title = '<img src=x onerror="alert(1)">';
    vi.mocked(searchKnowledge).mockResolvedValue({
      results: ["javascript:alert(1)", "http://pages.example.com/page-1", "https://name@pages.example.com/x", ""].map(
        (link, i) => ({
          ...IMPORTED,
          chunk_idx: i,
          title,
          source_link: link,
          synced_from: { ...SYNCED, name: "<b>notes</b>" },
        }),
      ),
    });
    await openAndFind("sluice");
    const list = await screen.findByRole("list", { name: "Passages found" });
    const rows = within(list).getAllByRole("listitem");
    expect(rows).toHaveLength(4);
    for (const row of rows) {
      expect(row).toHaveTextContent(title);
      // No check has completed: the age is not guessed.
      expect(row).toHaveTextContent("from <b>notes</b>, last check unknown");
    }
    expect(list.querySelector("img, b, a")).toBeNull();
    expect(within(list).queryByRole("link")).toBeNull();
  });

  // Fails when only an imported copy gets the link, when the link replaces the button that
  // opens the document in Loom or sits inside it, when it opens in the same tab or leaves
  // the referrer behind, or when the document's title and source date are not shown.
  it("a hit with a source link shows an external link and keeps the row button", async () => {
    const link = "https://wiki.example.com/retention";
    vi.mocked(searchKnowledge).mockResolvedValue({
      results: [
        { ...HIT, title: "Retention policy", source_link: link, source_modified_at: "2031-02-03T04:05:06+00:00" },
        { ...HIT, chunk_idx: 5 },
      ],
    });
    const { user, onOpen } = await openAndFind("retention");
    const [row, bare] = within(await screen.findByRole("list", { name: "Passages found" })).getAllByRole("listitem");
    // The title heads the row, and the address still tells two documents of one title apart.
    expect(row).toHaveTextContent("Retention policy");
    expect(row).toHaveTextContent("repo://handbook/retention.pdf");
    const open = within(row).getByRole("button", { name: OPENS });
    expect(open).toHaveAccessibleName(
      "Open Retention policy, repo://handbook/retention.pdf, Retention > Events, revision 3, page 7",
    );
    const external = within(row).getByRole("link", { name: "Source link: Retention policy (opens in a new tab)" });
    expect(external).toHaveAttribute("href", link);
    expect(external).toHaveAttribute("target", "_blank");
    expect(external).toHaveAttribute("rel", "noopener noreferrer");
    expect(open.contains(external)).toBe(false);
    expect(row).toHaveTextContent("Source date");
    expect(row.querySelector("time")).toHaveAttribute("datetime", "2031-02-03T04:05:06.000Z");
    // A hit of a document with no title, link or date: its address's last part, no link, no date.
    expect(bare).toHaveTextContent("retention.pdf");
    expect(within(bare).queryByRole("link")).toBeNull();
    expect(bare).not.toHaveTextContent("Source date");
    expect(await axeViolations(document.body)).toEqual([]);
    await user.click(open);
    expect(onOpen).toHaveBeenCalledWith(HIT.source_uri, undefined);
  });

  // Fails when a stored link reaches an `href` without the check: a script or data scheme,
  // plain http, a user name, a space, or a date that is no time shown as one.
  it("a script scheme is never rendered as a link", async () => {
    const refused = [
      "javascript:alert(1)",
      "JavaScript:alert(1)",
      "data:text/html,<script>alert(1)</script>",
      "http://wiki.example.com/retention",
      "https://name@wiki.example.com/retention",
      "https://wiki.example.com/a b",
    ];
    vi.mocked(searchKnowledge).mockResolvedValue({
      results: refused.map((source_link, i) => ({
        ...HIT,
        chunk_idx: i,
        title: "Retention policy",
        source_link,
        source_modified_at: "soon",
      })),
    });
    const { user, onOpen } = await openAndFind("retention");
    const list = await screen.findByRole("list", { name: "Passages found" });
    const rows = within(list).getAllByRole("listitem");
    expect(rows).toHaveLength(refused.length);
    expect(list.querySelector("a")).toBeNull();
    expect(list.innerHTML).not.toMatch(/javascript:|data:text/i);
    expect(list).not.toHaveTextContent("Source date");
    // The row still opens the document in Loom.
    await user.click(within(rows[0]).getByRole("button", { name: OPENS }));
    expect(onOpen).toHaveBeenCalledWith(HIT.source_uri, undefined);
  });

  // Fails when the count hides that an approximate index ranked the hits, or names a
  // method no leg used.
  it.each([
    [["hnsw"], "HNSW index"],
    [["brute_force"], "Brute force"],
    [["brute_force", "hnsw"], "HNSW index and Brute force"],
  ])("labels the method that served the search: %j", async (vector_methods, label) => {
    vi.mocked(searchKnowledge).mockResolvedValue({ results: [HIT], vector_methods, vector_index_skipped: [] });
    await openAndFind("events");
    await waitFor(() =>
      expect(screen.getByRole("status").textContent).toBe(`The best passage. Vector search method: ${label}.`),
    );
  });

  // Fails when an indexed namespace is scanned and the page does not say why.
  it.each([
    ["building", "index building"],
    ["merging", "index merging"],
    ["filtered", "filtered search"],
    ["page_size", "large page"],
    ["requested", "brute force requested"],
    ["unverified", "index not verified"],
    ["failed", "index failed"],
  ])("shows why an indexed namespace was scanned: %s", async (reason, words) => {
    vi.mocked(searchKnowledge).mockResolvedValue({
      results: [HIT],
      vector_methods: ["brute_force"],
      vector_index_skipped: [{ namespace: "docs", reason }],
    });
    await openAndFind("events");
    await waitFor(() =>
      expect(screen.getByRole("status").textContent).toBe(
        `The best passage. Vector search method: Brute force (${words}).`,
      ),
    );
  });

  // Fails when a search of several places gives a reason without the place it is about,
  // or prints a reason word this dashboard has no words for.
  it("names the place an index was skipped in, on a search of several", async () => {
    vi.mocked(searchKnowledge).mockResolvedValue({
      results: [{ ...HIT, namespace: "docs" }],
      vector_methods: ["brute_force", "hnsw"],
      vector_index_skipped: [
        { namespace: "docs", reason: "building" },
        { namespace: "wiki", reason: "a word a later server sends" },
      ],
    });
    render(
      <LibraryPassages
        identity={identity}
        namespaces={["wiki", "notes"]}
        everywhere
        placeLabel={(n) => `Place ${n}`}
        navEnabled
        onHitsShown={vi.fn()}
        onOpen={vi.fn()}
      />,
    );
    const user = userEvent.setup();
    await user.type(screen.getByLabelText("Passage to find"), "events");
    await user.click(screen.getByRole("button", { name: "Find" }));
    await waitFor(() =>
      expect(screen.getByRole("status").textContent).toBe(
        "The best passage. Vector search method: HNSW index and Brute force (index building in Place docs).",
      ),
    );
  });

  // Fails when a search with no vector leg, or an answer from a server older than the
  // fields, is labelled with a method.
  it.each([[{ vector_methods: [], vector_index_skipped: [] }], [{}]])(
    "shows no label for a lexical search: %j",
    async (ranked) => {
      vi.mocked(searchKnowledge).mockResolvedValue({ results: [HIT], ...ranked });
      await openAndFind("events");
      await waitFor(() => expect(screen.getByRole("status").textContent).toBe("The best passage"));
    },
  );

  // Fails when the page hides what ranked the lexical leg, names a method that ranked no
  // namespace, drops the vector method beside it, or prints a word it has no label for.
  it.each([
    [{ lexical_methods: ["postings"] }, "Lexical search method: Postings."],
    [{ lexical_methods: ["text"] }, "Lexical search method: Text."],
    [{ lexical_methods: ["postings", "text"] }, "Lexical search method: Postings and Text."],
    [{ lexical_methods: ["text", "a word a later server sends"] }, "Lexical search method: Text."],
    [
      { vector_methods: ["brute_force"], lexical_methods: ["postings"] },
      "Vector search method: Brute force. Lexical search method: Postings.",
    ],
  ])("shows the lexical method: %j", async (ranked, label) => {
    vi.mocked(searchKnowledge).mockResolvedValue({ results: [HIT], ...ranked });
    await openAndFind("events");
    await waitFor(() => expect(screen.getByRole("status").textContent).toBe(`The best passage. ${label}`));
  });

  it("shows no label when nothing was found", async () => {
    vi.mocked(searchKnowledge).mockResolvedValue({ results: [], vector_methods: ["hnsw"] });
    await openAndFind("events");
    await waitFor(() => expect(screen.getByRole("status").textContent).toBe("No passage answers that."));
  });

  // Fails when a hit offers no report, or reports the document in the page's namespace, at
  // another revision than the one cited, or under a copy's hashed address.
  it("offers Report a problem on a passage", async () => {
    vi.mocked(searchKnowledge).mockResolvedValueOnce({ results: [HIT, { ...IMPORTED, namespace: "handbook" }] });
    useStore.setState({
      whoami: { authenticated: true, subject: "ada@example.com", org: "o", roles: ["WRITER"], namespaces: ["*"] },
      identity: { ...identity, agent: "loom-ui" },
      myNamespaces: ["docs", "handbook"].map((namespace) => ({
        namespace,
        role: "writer" as const,
        status: "active" as const,
        visibility: "private" as const,
        description: "",
        joined_at: null,
        is_new: false,
      })),
    });
    const sent: Array<[string, Record<string, unknown>]> = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string, init?: RequestInit) => {
        const { consumer: _every, ...body } = JSON.parse(String(init?.body));
        sent.push([String(url).split("/v1/")[1], body]);
        if (String(url).endsWith("knowledge.reports.submit"))
          return Response.json({ report_id: "rep-1", state: "open", version: 1 });
        return Response.json({ found: true, source_uri: IMPORTED.source_uri, doc_id: "doc-2", revision: 2 });
      }),
    );
    const { user, onOpen } = await openAndFind("retention", vi.fn(), vi.fn(), {
      everywhere: true,
      placeLabel: (n) => n,
    });
    const [own, copy] = within(await screen.findByRole("list", { name: "Passages found" })).getAllByRole("listitem");
    expect(within(own).getByRole("button", { name: "Report a problem…: retention.pdf" })).toBeInTheDocument();
    await user.click(within(copy).getByRole("button", { name: "Report a problem…: Tide tables" }));
    // The report opens no document, and the dialog is named by the title, not the hash.
    const dialog = await screen.findByRole("dialog", { name: "Report a problem · Tide tables" });
    await user.click(await within(dialog).findByRole("radio", { name: "Incorrect" }));
    await user.click(within(dialog).getByLabelText("What is wrong (required)"));
    await user.paste("The sluice opens later.");
    await user.click(within(dialog).getByRole("button", { name: "File report" }));
    await within(dialog).findByText("Problem report filed");
    // Read and filed where the hit is, at the revision the hit cites.
    expect(sent).toEqual([
      ["knowledge.get", { org: "o", namespace: "handbook", source_uri: IMPORTED.source_uri }],
      [
        "knowledge.reports.submit",
        {
          org: "o",
          namespace: "handbook",
          kind: "incorrect",
          target_kind: "document",
          target_key: IMPORTED.source_uri,
          target_doc_id: "doc-2",
          target_version: 2,
          problem: "The sluice opens later.",
        },
      ],
    ]);
    expect(onOpen).not.toHaveBeenCalled();
  });
});
