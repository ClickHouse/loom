import userEvent from "@testing-library/user-event";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "../../test/rtl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { MyNamespaceEntry } from "../../api";
import {
  consolidateSources,
  listKnowledgeSources,
  listOrgSources,
  syncKnowledgeSourceNow,
  type ConsolidateAnswer,
  type ConsolidateOffer,
  type ConsolidateRetiring,
  type OrgDuplicateRow,
  type OrgLiveRow,
  type OrgSourcePage,
  type OrgSourceRow,
} from "../../api/knowledgeSources";
import { createGrant } from "../../api/grants";
import { listLiveSources, LIVE_SOURCES_MAX, type LiveSourceRow } from "../../api/live";
import { confirmAction } from "../../components/ConfirmDialog";
import { toast, toastError } from "../../components/Toast";
import { ListTime } from "../../components/ui/ListTime";
import { ApiError } from "../../lib/errors";
import { Coverage } from "../../flows/sourceDetail/Coverage";
import type {
  KnowledgeSource,
  KnowledgeSourceDetail,
  KnowledgeSourceProgress,
  KnowledgeSourceRate,
} from "../../lib/knowledgeSources";
import { listTime, listTimeTitle } from "../../lib/format";
import { sourceColumns } from "../../lib/sourceColumns";
import {
  DUPLICATE_COLUMNS,
  LIVE_COLUMNS,
  outcomeSummary,
  outcomeWord,
  STATE_WORDS,
  SYNCED_COLUMNS,
} from "../../lib/sourceHealthWords";
import { useStore } from "../../lib/state";
import { administered } from "./administered";
import { HealthSources, NS_PAGE } from "./HealthSources";

vi.mock("../../api/knowledgeSources", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api/knowledgeSources")>()),
  listOrgSources: vi.fn(),
  consolidateSources: vi.fn(),
  listKnowledgeSources: vi.fn(),
  syncKnowledgeSourceNow: vi.fn(),
}));
vi.mock("../../api/live", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api/live")>()),
  listLiveSources: vi.fn(),
}));
vi.mock("../../api/grants", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api/grants")>()),
  createGrant: vi.fn(),
}));
vi.mock("../../components/ConfirmDialog", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../components/ConfirmDialog")>()),
  confirmAction: vi.fn(),
}));
vi.mock("../../components/Toast", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../components/Toast")>()),
  toast: vi.fn(),
  toastError: vi.fn(),
}));

const NOW = Date.now();
const ago = (ms: number) => new Date(NOW - ms).toISOString();
const ahead = (ms: number) => new Date(NOW + ms).toISOString().replace(/\.\d+Z$/, "Z");

const rate = (over: Partial<KnowledgeSourceRate>): KnowledgeSourceRate => ({
  state: "ok",
  declared_rps: null,
  learned_rps: null,
  rate_rps: null,
  paused_until: "",
  rate_limited_24h: 0,
  ...over,
});

const synced = (over: Partial<OrgSourceRow> = {}): OrgSourceRow => ({
  namespace: "team-a",
  name: "handbook",
  kind: "gdrive",
  state: "current",
  last_synced_at: ago(10 * 60_000),
  lag_bound_s: 3 * 3600,
  detail: "",
  rate: null,
  can_retry: true,
  ...over,
});

const live = (over: Partial<OrgLiveRow> = {}): OrgLiveRow => ({
  namespace: "team-a",
  name: "warehouse",
  engine: "clickhouse",
  breaker: "closed",
  opened_at: null,
  outcomes_24h: { searched: 12 },
  org_cap: 4,
  ...over,
});

const page = (over: Partial<OrgSourcePage> = {}): OrgSourcePage => ({
  sources: [],
  live: [],
  next: null,
  ...over,
});

type Read = (body: Parameters<typeof listOrgSources>[0]) => OrgSourcePage | Promise<OrgSourcePage>;

/** Answers each table's read from its own function of the request. */
function answer(sources: Read, lives: Read = () => page({ live: [live()] }), dupes: Read = () => page()) {
  vi.mocked(listOrgSources).mockImplementation(async (body) =>
    body.rows === "live" ? lives(body) : body.rows === "duplicates" ? dupes(body) : sources(body),
  );
}

const orgCalls = (rows: "synced" | "live" | "duplicates") =>
  vi.mocked(listOrgSources).mock.calls.filter(([b]) => b.rows === rows);
const syncedTable = () => screen.findByRole("table", { name: "Synced sources" });
const liveTable = () => screen.findByRole("table", { name: "Live sources" });
const headers = (table: HTMLElement) =>
  within(table)
    .getAllByRole("columnheader")
    .map((h) => h.textContent);
/** The row of `table` that shows `text`, found again on each try: a table the tab draws again
 *  (a fallback to the namespace path) is a new element. */
function rowOf(table: "Synced sources" | "Live sources", text: string): Promise<HTMLElement> {
  return waitFor(() => {
    const row = within(screen.getByRole("table", { name: table }))
      .getByText(text)
      .closest("tr");
    if (!row) throw new Error(`no row for ${text}`);
    return row;
  });
}
const cellsOf = (row: HTMLElement) => within(row).getAllByRole("cell");
/** Each cell's text, without the column label the table repeats in it for a narrow screen. */
const cells = (row: HTMLElement) =>
  cellsOf(row).map((cell, i) => {
    const label = (row.closest("table")?.querySelectorAll("th")[i]?.textContent ?? "").trim();
    const text = cell.textContent ?? "";
    return label && text.startsWith(label) ? text.slice(label.length) : text;
  });
/** Picks a state in the synced table's State filter: Click UI's Select opens its options
 *  in a popover dialog, the last one open. */
async function pickState(words: string) {
  await userEvent.click(screen.getByLabelText(/^State$/));
  const options = (await screen.findAllByRole("dialog")).at(-1) as HTMLElement;
  await userEvent.click(await within(options).findByText(words));
}
const tick = () =>
  act(async () => {
    await vi.advanceTimersByTimeAsync(30_000);
  });

const grant = (namespace: string): MyNamespaceEntry => ({
  namespace,
  role: "admin",
  status: "active",
  visibility: "private",
  description: "",
  joined_at: null,
  is_new: false,
});

function asOrgAdmin() {
  useStore.setState({
    identity: { org: "acme", namespace: "team-a", agent: "loom-ui" },
    // An org admin's own token: whoami answers its reach (`reads_org`, `org_reach`).
    whoami: {
      authenticated: true,
      subject: "o@example.com",
      org: "acme",
      roles: ["ORG_ADMIN"],
      reads_org: true,
      org_reach: true,
    },
    myNamespaces: [],
  });
}

function asNamespaceAdmin(namespaces: string[]) {
  useStore.setState({
    identity: { org: "acme", namespace: namespaces[0] ?? "team-a", agent: "loom-ui" },
    whoami: { authenticated: true, subject: "n@example.com", org: "acme", roles: ["USER"] },
    myNamespaces: namespaces.map(grant),
  });
}

/** One `knowledge.source.list` entry, of the fields the tab reads. */
// A namespace's live source as `live.source.list` answers it, without a namespace admin's
// fields unless `over` sets them.
const liveRow = (name: string, over: Partial<LiveSourceRow> = {}): LiveSourceRow => ({
  name,
  source_id: `src_${name}`,
  engine: "clickhouse",
  credential_mode: "service",
  generation: 1,
  check_state: "ready",
  serving: "ready",
  checked_at: null,
  check_ok_at: null,
  check_expires_at: null,
  objects: [],
  cluster_reads: false,
  active_spec: "",
  pending_spec: "",
  operations: [],
  ad_hoc_sql: false,
  ...over,
});

const entry = (
  name: string,
  sync: Record<string, unknown>,
  rate?: KnowledgeSourceRate | null,
  over: Partial<KnowledgeSource> = {},
) =>
  ({
    name,
    kind: "gdrive",
    credential_mode: "shared",
    access: "namespace",
    sync: { last_synced_at: "", status: "ok", error: "", ...sync },
    rate,
    ...over,
  }) as unknown as KnowledgeSource;

// A full listing on its way: a backfill, which has not yet completed a listing.
const backfill: KnowledgeSourceProgress = {
  engine: "table",
  scope: "all",
  pages_listed: 2,
  documents_done: 40,
  documents_total_estimate: 120_000,
  rate_per_hour: 1210,
  items_done: null,
  items_total: null,
  listing_started_at: ago(3600_000),
  listing_ended_at: "",
};
// A source whose copies only some readers read, as anyone but a platform admin sees it:
// its Progress reads a dash, whatever count it carries.
const admitted: KnowledgeSourceProgress = { engine: "native", scope: "admitted", documents_done: 7 };
const FIRST_COMPLETE = ago(30 * 86_400_000);
// A list entry's sync block as far as the Library row reads it.
const listedSync = (first_full_at: string) => ({ first_full_at, documents_seen: 40, unconverted_reasons: {} });

/** The Library row's Progress text and the Coverage line of a source's details, for the
 *  `knowledge.source.list` entry `s`: the words the tab's Progress cell must equal. */
function libraryProgress(s: KnowledgeSource): { row: string; coverage: string } {
  const row = sourceColumns(s).find((c) => c.key === "progress")?.text ?? "";
  const caller = { subject: undefined, admin: false, writer: false, orgAdmin: false, closed: false };
  const channels = {
    busy: null,
    expired: false,
    headingId: "channels",
    rowRef: () => {},
    onReadAgain: () => {},
    onRemove: () => {},
  };
  const { container, unmount } = render(
    <Coverage
      org="acme"
      namespace="team-a"
      detail={s as KnowledgeSourceDetail}
      caller={caller}
      hidden
      channels={channels}
      onWaitingChanged={() => {}}
    />,
  );
  const coverage = within(container).getByText("Progress", { selector: "dt" }).nextElementSibling?.textContent ?? "";
  unmount();
  return { row, coverage };
}

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.clearAllMocks();
  useStore.setState({ whoami: null, identity: null, myNamespaces: null });
});

describe("HealthSources for an org admin", () => {
  beforeEach(asOrgAdmin);

  // Fails when a column is added for a field already shown, or a cell reads another field.
  it("draws each table's columns and every synced and live cell", async () => {
    const until = ahead(20 * 60_000);
    const probed = ago(5 * 60_000);
    answer(() =>
      page({
        sources: [
          synced({
            name: "handbook",
            rate: rate({ state: "ok", learned_rps: 0.8333 }),
            last_success_age_s: 7_200,
            probe: { status: "failed", at: probed, failures: 3, reason: "credential_refused" },
          }),
          synced({
            name: "faq",
            state: "behind",
            last_synced_at: null,
            rate: rate({ state: "paused", paused_until: until }),
          }),
          synced({
            name: "notes",
            state: "paused",
            lag_bound_s: null,
            rate: rate({ state: "throttled", rate_limited_24h: 7 }),
            failed_counts: { item: 0, dependency: 0, queued: 5 },
          }),
        ],
      }),
    );
    render(<HealthSources />);
    expect(headers(await syncedTable())).toEqual([...SYNCED_COLUMNS]);
    expect(headers(await liveTable())).toEqual([...LIVE_COLUMNS]);
    expect(orgCalls("synced")[0][0]).toEqual({ org: "acme", rows: "synced", page_size: 50 });
    expect(orgCalls("live")[0][0]).toEqual({ org: "acme", rows: "live", page_size: 50 });

    const handbook = cells(await rowOf("Synced sources", "handbook"));
    const probeTime = render(<ListTime time={probed} quiet />).container.textContent;
    expect(handbook).toEqual([
      "team-a",
      "handbook",
      "Google Drive",
      STATE_WORDS.current,
      expect.stringContaining(listTime(ago(10 * 60_000))),
      "—",
      "—",
      "2h 0m / 3h 0m",
      "0.83 req/s",
      "—",
      `Failed ×3: credential refused · ${probeTime}`,
    ]);
    const faq = cells(await rowOf("Synced sources", "faq"));
    expect(faq[3]).toContain(STATE_WORDS.behind);
    expect(faq[4]).toContain("never");
    expect(faq[7]).toBe("— / 3h 0m · past its bound");
    // A pause's end reads as the same list time the Library and the source's Overview draw.
    const { container } = render(<ListTime time={until} quiet />);
    expect(faq[8]).toBe(`Paused until ${container.textContent}`);
    expect(faq.slice(9)).toEqual(["—", "—"]);
    const notes = cells(await rowOf("Synced sources", "notes"));
    expect(notes[3]).toContain(STATE_WORDS.paused);
    expect(notes[7]).toBe("—");
    expect(notes[8]).toContain("Throttled · 7 in 24 h");
    expect(notes[9]).toBe("5 queued");

    const warehouse = cells(await rowOf("Live sources", "warehouse"));
    expect(warehouse).toEqual(["team-a", "warehouse", "clickhouse", "Closed", "searched 12"]);
    expect(screen.getByText("This org may run 4 live legs at once across the deployment.")).toBeInTheDocument();
    expect(
      screen.getByText("Sources with a live read in the last 24 hours or a breaker change in the last 7 days."),
    ).toBeInTheDocument();
  });

  it("cuts a long last error at 120 characters behind Show all, and draws markup as text", async () => {
    const long = `${"a".repeat(120)}${"b".repeat(180)}`;
    answer(() =>
      page({
        sources: [
          synced({ name: "long", state: "not_syncing", detail: long }),
          synced({ name: "marked", state: "not_syncing", detail: "<b>x</b>" }),
          synced({ name: "quiet" }),
        ],
      }),
    );
    render(<HealthSources />);
    const state = cellsOf(await rowOf("Synced sources", "long"))[3];
    expect(state).toHaveTextContent(`${STATE_WORDS.not_syncing}${"a".repeat(120)}…`);
    const more = within(state).getByText("Show all");
    expect(more.closest("details")).not.toHaveAttribute("open");
    expect(more.closest("details")).toHaveTextContent("b".repeat(180));
    const marked = cellsOf(await rowOf("Synced sources", "marked"))[3];
    expect(within(marked).getByText("<b>x</b>")).toBeInTheDocument();
    expect(marked.querySelector("b")).toBeNull();
    expect(within(cellsOf(await rowOf("Synced sources", "quiet"))[3]).queryByText("Show all")).toBeNull();
  });

  // Fails when a status whose tip names the remedy shows its raw code or the upstream's
  // words, or another status loses its detail line.
  it("words a remedy status or a rate limit as its badge and tip in place of the detail", async () => {
    const until = ahead(3600_000);
    const action = "Ask an admin of the upstream account to turn the API back on.";
    answer(() =>
      page({
        sources: [
          synced({
            name: "off",
            state: "not_syncing",
            status: "upstream_disabled",
            detail: "the upstream API is turned off (accessnotconfigured)",
            disabled: { reason: "accessnotconfigured", action, at: ago(60_000) },
          }),
          synced({
            name: "budget",
            state: "not_syncing",
            status: "upstream_budget_unavailable",
            detail: "upstream_budget_unavailable",
          }),
          synced({
            name: "limited",
            state: "paused",
            status: "rate_limited",
            detail: "rate_limited",
            rate: rate({ state: "paused", paused_until: until }),
          }),
          synced({ name: "failing", state: "not_syncing", status: "failed", detail: "http_500" }),
          synced({ name: "older", state: "not_syncing", detail: "http_502" }),
        ],
      }),
    );
    render(<HealthSources />);
    const headerRow = await syncedTable();
    expect(headers(headerRow)).toEqual(SYNCED_COLUMNS);
    const off = cells(await rowOf("Synced sources", "off"))[3];
    expect(off).toBe(`${STATE_WORDS.not_syncing}Upstream API turned off${action}`);
    const budget = cells(await rowOf("Synced sources", "budget"))[3];
    expect(budget).toContain("Waiting to sync");
    expect(budget).not.toContain("upstream_budget_unavailable");
    const limited = cells(await rowOf("Synced sources", "limited"))[3];
    expect(limited).toContain("Rate limited");
    expect(limited).toContain(listTimeTitle(until));
    expect(limited).not.toContain("rate_limited");
    expect(cells(await rowOf("Synced sources", "failing"))[3]).toBe(`${STATE_WORDS.not_syncing}http_500`);
    // An older server's row carries no status: its detail line stays.
    expect(cells(await rowOf("Synced sources", "older"))[3]).toBe(`${STATE_WORDS.not_syncing}http_502`);
  });

  // Fails when a source behind through one container does not name it as the State cell's
  // last line, when a tracker project reads as a bare id or costs a call of its own, or when a
  // row with none gets a line.
  it("names the channel, project or repository behind longest under the state's other lines", async () => {
    const until = ahead(3600_000);
    answer(() =>
      page({
        sources: [
          synced({ name: "chat", kind: "slack", state: "behind", lagging_container: "design" }),
          synced({
            name: "tracker",
            kind: "linear",
            state: "behind",
            detail: "listing: a container could not be read",
            lagging_container: "0b6d7a52",
          }),
          synced({
            name: "issues",
            kind: "github",
            state: "paused",
            status: "rate_limited",
            detail: "rate_limited",
            rate: rate({ state: "paused", paused_until: until }),
            lagging_container: "acme/api",
          }),
          synced({ name: "handbook", lagging_container: "" }),
        ],
      }),
    );
    render(<HealthSources />);
    expect(cells(await rowOf("Synced sources", "chat"))[3]).toBe(`${STATE_WORDS.behind}Behind: design`);
    const tracker = cells(await rowOf("Synced sources", "tracker"))[3];
    expect(tracker).toBe(`${STATE_WORDS.behind}listing: a container could not be readBehind: project 0b6d7a52`);
    const issues = cells(await rowOf("Synced sources", "issues"))[3];
    expect(issues).toContain("Rate limited");
    expect(issues.endsWith("Behind: acme/api")).toBe(true);
    expect(cells(await rowOf("Synced sources", "handbook"))[3]).toBe(STATE_WORDS.current);
    expect(orgCalls("synced")).toHaveLength(1);
  });

  // The upstream API is turned off between two polls: the next refresh's State cell reads
  // not syncing, the badge and the admin action.
  it("shows a source whose upstream API was turned off within one refresh, with the admin action", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const action = "Ask an admin of the upstream account to turn the API back on.";
    let off = false;
    answer(() =>
      page({
        sources: [
          off
            ? synced({
                name: "docs",
                state: "not_syncing",
                status: "upstream_disabled",
                detail: "the upstream API is turned off (accessnotconfigured)",
                disabled: { reason: "accessnotconfigured", action, at: ago(60_000) },
              })
            : synced({ name: "docs", status: "ok" }),
        ],
      }),
    );
    render(<HealthSources />);
    expect(cells(await rowOf("Synced sources", "docs"))[3]).toBe(STATE_WORDS.current);
    off = true;
    await tick();
    await waitFor(async () =>
      expect(cells(await rowOf("Synced sources", "docs"))[3]).toBe(
        `${STATE_WORDS.not_syncing}Upstream API turned off${action}`,
      ),
    );
    expect(orgCalls("synced")).toHaveLength(2);
  });

  it("pages with Next and Previous, each reading its own cursor", async () => {
    answer((body) =>
      body.cursor === "c2"
        ? page({ sources: [synced({ name: "second" })] })
        : page({
            sources: [synced({ name: "first" })],
            next: {
              op: "knowledge.source.list_org",
              arguments: { org: "acme", rows: "synced", page_size: 50, cursor: "c2" },
            },
          }),
    );
    render(<HealthSources />);
    await rowOf("Synced sources", "first");
    const pager = screen.getByRole("navigation", { name: "Pages of synced sources" });
    expect(within(pager).getByRole("button", { name: "Previous" })).toBeDisabled();
    await userEvent.click(within(pager).getByRole("button", { name: "Next" }));
    await rowOf("Synced sources", "second");
    expect(orgCalls("synced").at(-1)?.[0]).toEqual({ org: "acme", rows: "synced", page_size: 50, cursor: "c2" });
    expect(within(pager).getByText("Page 2")).toBeInTheDocument();
    await userEvent.click(within(pager).getByRole("button", { name: "Previous" }));
    await rowOf("Synced sources", "first");
    expect(orgCalls("synced").at(-1)?.[0]).toEqual({ org: "acme", rows: "synced", page_size: 50 });
  });

  // Fails when the totals leave the line on a later page, which answers none.
  it("shows the first page's totals above the table, and keeps them while paging", async () => {
    answer((body) =>
      body.cursor === "c2"
        ? page({ sources: [synced({ name: "second" })], totals: null })
        : page({
            sources: [synced({ name: "first" })],
            totals: { sources: 7, failing: 2 },
            next: {
              op: "knowledge.source.list_org",
              arguments: { org: "acme", rows: "synced", page_size: 50, cursor: "c2" },
            },
          }),
    );
    render(<HealthSources />);
    await rowOf("Synced sources", "first");
    expect(screen.getByText("7 sources · 2 failing")).toBeInTheDocument();
    const pager = screen.getByRole("navigation", { name: "Pages of synced sources" });
    await userEvent.click(within(pager).getByRole("button", { name: "Next" }));
    await rowOf("Synced sources", "second");
    expect(screen.getByText("7 sources · 2 failing")).toBeInTheDocument();
  });

  // Fails when a refresh whose totals read failed leaves an earlier read's counts on show.
  it("drops the totals line when a refresh of the first page could not read them", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    let unread = false;
    answer(() =>
      unread
        ? page({
            sources: [synced({ name: "handbook" })],
            totals: null,
            degraded: ["knowledge.source.list_org: totals_unread (TimeoutError)"],
          })
        : page({ sources: [synced({ name: "handbook" })], totals: { sources: 7, failing: 2 } }),
    );
    render(<HealthSources />);
    await screen.findByText("7 sources · 2 failing");
    unread = true;
    await tick();
    await waitFor(() => expect(screen.queryByText("7 sources · 2 failing")).toBeNull());
    expect(screen.getByRole("table", { name: "Synced sources" })).toHaveTextContent("handbook");
  });

  // Fails when the filter offers a state no source reads, such as a live registration's
  // Failed, which the server refuses as a filter.
  it("offers every source state and no other in the State filter", async () => {
    answer(() => page({ sources: [synced()] }));
    render(<HealthSources />);
    await rowOf("Synced sources", "handbook");
    await userEvent.click(screen.getByLabelText(/^State$/));
    const options = (await screen.findAllByRole("dialog")).at(-1) as HTMLElement;
    const offered = [...options.querySelectorAll("[cui-select-item]")].map((item) => item.textContent);
    expect(offered).toEqual(["All states", "Current", "Behind", "Not syncing", "Paused", "Unknown"]);
  });

  // Fails when the filter keeps the cursor of the page shown, or Next drops the filter.
  it("sends a picked state from the first page, and Next sends the page's next arguments", async () => {
    const next = { org: "acme", rows: "synced" as const, page_size: 50, states: ["paused"], cursor: "p2" };
    answer((body) => {
      if (body.states?.includes("paused"))
        return body.cursor
          ? page({ sources: [synced({ name: "paused-2", state: "paused" })] })
          : page({
              sources: [synced({ name: "paused-1", state: "paused" })],
              next: { op: "knowledge.source.list_org", arguments: next },
            });
      return body.cursor === "c2"
        ? page({ sources: [synced({ name: "second" })] })
        : page({
            sources: [synced({ name: "first" })],
            next: {
              op: "knowledge.source.list_org",
              arguments: { org: "acme", rows: "synced", page_size: 50, cursor: "c2" },
            },
          });
    });
    render(<HealthSources />);
    await rowOf("Synced sources", "first");
    const pager = () => screen.getByRole("navigation", { name: "Pages of synced sources" });
    await userEvent.click(within(pager()).getByRole("button", { name: "Next" }));
    await rowOf("Synced sources", "second");
    await pickState(STATE_WORDS.paused);
    await rowOf("Synced sources", "paused-1");
    expect(orgCalls("synced").at(-1)?.[0]).toEqual({ org: "acme", rows: "synced", page_size: 50, states: ["paused"] });
    expect(within(pager()).getByText("Page 1")).toBeInTheDocument();
    await userEvent.click(within(pager()).getByRole("button", { name: "Next" }));
    await rowOf("Synced sources", "paused-2");
    expect(orgCalls("synced").at(-1)?.[0]).toEqual(next);
    await pickState("All states");
    await rowOf("Synced sources", "first");
    expect(orgCalls("synced").at(-1)?.[0]).toEqual({ org: "acme", rows: "synced", page_size: 50 });
  });

  // Fails when going back to a filter reads the page it was on before another filter.
  it("starts a filter picked again at its first page", async () => {
    answer((body) => {
      if (body.states) return page({ sources: [synced({ name: "paused-1", state: "paused" })] });
      return body.cursor === "c2"
        ? page({ sources: [synced({ name: "second" })] })
        : page({
            sources: [synced({ name: "first" })],
            next: {
              op: "knowledge.source.list_org",
              arguments: { org: "acme", rows: "synced", page_size: 50, cursor: "c2" },
            },
          });
    });
    render(<HealthSources />);
    await rowOf("Synced sources", "first");
    const pager = () => screen.getByRole("navigation", { name: "Pages of synced sources" });
    await userEvent.click(within(pager()).getByRole("button", { name: "Next" }));
    await rowOf("Synced sources", "second");
    await pickState(STATE_WORDS.paused);
    await rowOf("Synced sources", "paused-1");
    await pickState("All states");
    await rowOf("Synced sources", "first");
    expect(orgCalls("synced").at(-1)?.[0]).toEqual({ org: "acme", rows: "synced", page_size: 50 });
    expect(within(pager()).getByText("Page 1")).toBeInTheDocument();
  });

  // Fails when a filtered page with no match reads as an org with no sources, or hides Next.
  it("words a filtered page with no match by whether more sources remain to read", async () => {
    let more = true;
    answer((body) =>
      body.states
        ? page({
            next: more
              ? {
                  op: "knowledge.source.list_org",
                  arguments: { ...body, cursor: "s2" },
                }
              : null,
          })
        : page({ sources: [synced({ name: "first" })] }),
    );
    render(<HealthSources />);
    await rowOf("Synced sources", "first");
    await pickState(STATE_WORDS.not_syncing);
    expect(await screen.findByText("No matching sources among the sources this page read")).toBeInTheDocument();
    const pager = screen.getByRole("navigation", { name: "Pages of synced sources" });
    expect(within(pager).getByRole("button", { name: "Next" })).toBeEnabled();
    more = false;
    await userEvent.click(within(pager).getByRole("button", { name: "Next" }));
    expect(await screen.findByText("No matching sources")).toBeInTheDocument();
    expect(orgCalls("synced").at(-1)?.[0]).toEqual({
      org: "acme",
      rows: "synced",
      page_size: 50,
      states: ["not_syncing"],
      cursor: "s2",
    });
    expect(screen.queryByText("No document sources in this org.")).toBeNull();
  });

  // Fails when an older server's unfiltered rows read as rows of the picked state, on the
  // page that named the filter or on the pages its `next` leads to, which carry none.
  it("says when the server answered without reading the state filter, on every later page", async () => {
    answer((body) =>
      body.cursor === "c2"
        ? page({ sources: [synced({ name: "second" })] })
        : page({
            sources: [synced({ name: "handbook" })],
            ...(body.states ? { ignored_args: ["states"] } : {}),
            // An older server's `next.arguments` are its own input, which dropped `states`.
            next: {
              op: "knowledge.source.list_org",
              arguments: { org: "acme", rows: "synced", page_size: 50, cursor: "c2" },
            },
          }),
    );
    render(<HealthSources />);
    await rowOf("Synced sources", "handbook");
    expect(screen.queryByText("This server does not filter by state yet.")).toBeNull();
    await pickState(STATE_WORDS.paused);
    expect(await screen.findByText("This server does not filter by state yet.")).toBeInTheDocument();
    expect(screen.getByRole("table", { name: "Synced sources" })).toHaveTextContent("handbook");
    const pager = screen.getByRole("navigation", { name: "Pages of synced sources" });
    await userEvent.click(within(pager).getByRole("button", { name: "Next" }));
    await rowOf("Synced sources", "second");
    expect(orgCalls("synced").at(-1)?.[0]).not.toHaveProperty("states");
    expect(screen.getByText("This server does not filter by state yet.")).toBeInTheDocument();
  });

  // Fails when another org is read with the cursor of the org shown before.
  it("starts another org on its first page, without the last org's cursor", async () => {
    answer((body) => {
      if (body.org === "globex") return page({ sources: [synced({ name: "theirs" })] });
      return body.cursor === "c2"
        ? page({ sources: [synced({ name: "second" })] })
        : page({
            sources: [synced({ name: "first" })],
            next: {
              op: "knowledge.source.list_org",
              arguments: { org: "acme", rows: "synced", page_size: 50, cursor: "c2" },
            },
          });
    });
    render(<HealthSources />);
    await rowOf("Synced sources", "first");
    const pager = screen.getByRole("navigation", { name: "Pages of synced sources" });
    await userEvent.click(within(pager).getByRole("button", { name: "Next" }));
    await rowOf("Synced sources", "second");
    act(() => {
      useStore.setState({
        identity: { org: "globex", namespace: "team-a", agent: "loom-ui" },
        whoami: {
          authenticated: true,
          subject: "o@example.com",
          org: "globex",
          roles: ["ORG_ADMIN"],
          reads_org: true,
          org_reach: true,
        },
      });
    });
    await rowOf("Synced sources", "theirs");
    const theirs = orgCalls("synced").filter(([b]) => b.org === "globex");
    expect(theirs.map(([b]) => b)).toEqual([{ org: "globex", rows: "synced", page_size: 50 }]);
    expect(screen.queryByRole("navigation", { name: "Pages of synced sources" })).toBeNull();
  });

  // Fails when a refresh blanks shown rows, or a failed one replaces them with the error.
  it("keeps the rows through a failed refresh, with a line Retry or the next good read removes", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    let fail = false;
    answer(() => {
      if (fail) throw new ApiError({ status: 503, code: "", message: "unavailable", requestId: "req-42" });
      return page({ sources: [synced({ name: "handbook" })] });
    });
    render(<HealthSources />);
    await rowOf("Synced sources", "handbook");
    fail = true;
    await tick();
    const line = await screen.findByText(/couldn't refresh the sources/);
    expect(line.closest("[role=status]")).toHaveTextContent("Request id req-42.");
    expect(screen.getByRole("table", { name: "Synced sources" })).toHaveTextContent("handbook");
    expect(screen.queryByRole("alert")).toBeNull();
    const before = orgCalls("synced").length;
    fail = false;
    fireEvent.click(within(line.closest("[role=status]") as HTMLElement).getByRole("button", { name: "Retry" }));
    await waitFor(() => expect(screen.queryByText(/couldn't refresh the sources/)).toBeNull());
    expect(orgCalls("synced")).toHaveLength(before + 1);
    expect(orgCalls("synced").at(-1)?.[0]).toEqual({ org: "acme", rows: "synced", page_size: 50 });
  });

  // Fails when a refresh answered by a replica without the op replaces the tables for good.
  it("reads a missing op on a refresh as a failed refresh, which the next good read clears", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    let name = "handbook";
    let absent = false;
    answer(() => {
      if (absent) throw new ApiError({ status: 404, code: "UNKNOWN_OP", message: "" });
      return page({ sources: [synced({ name })] });
    });
    render(<HealthSources />);
    await rowOf("Synced sources", "handbook");
    absent = true;
    await tick();
    await screen.findByText(/couldn't refresh the sources/);
    expect(screen.getByRole("table", { name: "Synced sources" })).toHaveTextContent("handbook");
    expect(screen.queryByText("This server does not serve the org-wide source list yet.")).toBeNull();
    absent = false;
    name = "faq";
    await tick();
    await rowOf("Synced sources", "faq");
    expect(screen.queryByText(/couldn't refresh the sources/)).toBeNull();
  });

  // The breaker opens between two polls: the row says so, with why and since when.
  it("shows a breaker that opened within one refresh, with its likeliest reason and time", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const opened = ago(60_000);
    let open = false;
    answer(
      () => page(),
      () =>
        page({
          live: [
            open
              ? live({
                  breaker: "open",
                  opened_at: opened,
                  outcomes_24h: { "unavailable:upstream_error": 3, "unavailable:breaker_open": 2 },
                })
              : live(),
          ],
        }),
    );
    render(<HealthSources />);
    expect(cells(await rowOf("Live sources", "warehouse"))[3]).toBe("Closed");
    open = true;
    await tick();
    const { container } = render(<ListTime time={opened} quiet />);
    await waitFor(async () =>
      expect(cells(await rowOf("Live sources", "warehouse"))[3]).toBe(
        `Open: ${outcomeWord("unavailable:upstream_error")} · since ${container.textContent}`,
      ),
    );
    expect(screen.getAllByText(/live legs at once/)).toHaveLength(1);
  });

  it("shows a failed first read's error with its request id, keeps the other table, and retries that page", async () => {
    let fail = true;
    answer(() => {
      if (fail) throw new ApiError({ status: 503, code: "", message: "unavailable", requestId: "req-7" });
      return page({ sources: [synced({ name: "handbook" })] });
    });
    render(<HealthSources />);
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("Couldn't load sources");
    expect(alert).toHaveTextContent("req-7");
    await rowOf("Live sources", "warehouse");
    fail = false;
    await userEvent.click(within(alert).getByRole("button", { name: "Retry" }));
    await rowOf("Synced sources", "handbook");
    expect(orgCalls("synced").at(-1)?.[0]).toEqual({ org: "acme", rows: "synced", page_size: 50 });
  });

  it("reads empty pages as their empty lines, and a live_unread note as the warning in their place", async () => {
    answer(
      () => page(),
      () => page(),
    );
    render(<HealthSources />);
    expect(await screen.findByText("No document sources in this org.")).toBeInTheDocument();
    expect(
      await screen.findByText("No live source ran in the last 24 hours or changed its breaker in the last 7 days."),
    ).toBeInTheDocument();
    cleanup();
    answer(
      () => page({ degraded: ["knowledge.source.list_org: rate_unread (TimeoutError)"] }),
      () => page({ degraded: ["knowledge.source.list_org: live_unread (TimeoutError)"] }),
    );
    render(<HealthSources />);
    expect(
      await screen.findByText("Live sources could not be read; this table may be missing rows."),
    ).toBeInTheDocument();
    expect(screen.getByText("Upstream rates could not be read; the Rate column shows none.")).toBeInTheDocument();
    expect(screen.queryByText(/No live source ran/)).toBeNull();
  });

  // Fails when a concurrency raised with `loom settings set` waits past one refresh to show.
  it("captions the synced table with the sync turns each pod runs at once, read again on each refresh", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    let concurrency = 4;
    answer(() => page({ sources: [synced({ name: "handbook" })], sync_concurrency: concurrency }));
    render(<HealthSources />);
    await rowOf("Synced sources", "handbook");
    expect(await screen.findByText("Up to 4 sync turns at once on each pod that runs sync turns.")).toBeInTheDocument();
    concurrency = 8;
    await tick();
    expect(await screen.findByText("Up to 8 sync turns at once on each pod that runs sync turns.")).toBeInTheDocument();
    expect(screen.queryByText(/Up to 4 sync turns/)).toBeNull();
  });

  it("shows no concurrency caption for an answer without the field", async () => {
    answer(() => page({ sources: [synced({ name: "handbook" })] }));
    render(<HealthSources />);
    await rowOf("Synced sources", "handbook");
    expect(screen.queryByText(/sync turns? at once/)).toBeNull();
  });

  it("says a server without the op does not serve the list", async () => {
    vi.mocked(listOrgSources).mockRejectedValue(new ApiError({ status: 404, code: "UNKNOWN_OP", message: "" }));
    render(<HealthSources />);
    expect(await screen.findByText("This server does not serve the org-wide source list yet.")).toBeInTheDocument();
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("falls back to the namespaces it administers when the server refuses the org-wide list", async () => {
    useStore.setState({ myNamespaces: [grant("team-a")] });
    vi.mocked(listOrgSources).mockRejectedValue(new ApiError({ status: 403, code: "AUTH_INSUFFICIENT", message: "" }));
    vi.mocked(listKnowledgeSources).mockResolvedValue({ sources: [entry("handbook", {})], enabled: true });
    vi.mocked(listLiveSources).mockResolvedValue({ sources: [] });
    render(<HealthSources />);
    await rowOf("Synced sources", "handbook");
    expect(vi.mocked(listKnowledgeSources).mock.calls[0][0]).toEqual({ org: "acme", namespace: "team-a" });
    // The namespace's own list holds every live source registered in it, so no window is named.
    expect(await screen.findByText("No live sources in the namespaces you administer.")).toBeInTheDocument();
    expect(screen.queryByText(/in the last 24 hours/)).toBeNull();
    // Nor the sync concurrency, which only the org-wide list carries.
    expect(screen.queryByText(/sync turns? at once/)).toBeNull();
  });
});

describe("Health → Sources listing columns", () => {
  beforeEach(asOrgAdmin);

  // Fails when the Progress cell words a listing otherwise than the Library row and the
  // source's Coverage line, drops the write rate, shows a first complete listing before
  // one ended, or when an older server's row, which sends neither field, or a source shown
  // `admitted` shows anything but dashes.
  it("words each row's progress as the Library does, with its first complete listing", async () => {
    answer(() =>
      page({
        sources: [
          synced({ name: "orders", kind: "mcp", first_full_at: "", progress: backfill }),
          synced({ name: "handbook", first_full_at: FIRST_COMPLETE, progress: { ...backfill, engine: "native" } }),
          synced({ name: "private", first_full_at: "", progress: admitted }),
          synced({ name: "older" }),
        ],
      }),
    );
    render(<HealthSources />);
    const columns = [...SYNCED_COLUMNS];
    const [first, progress] = [columns.indexOf("First complete"), columns.indexOf("Progress")];
    const orders = cells(await rowOf("Synced sources", "orders"));
    const library = libraryProgress(entry("orders", listedSync(""), null, { progress: backfill }));
    expect(orders[progress]).toBe("40 of ~120,000 documents, 2 pages so far · 1,210/h");
    expect(orders[progress]).toBe(library.row);
    expect(orders[progress]).toBe(library.coverage);
    expect(orders[first]).toBe("—");
    const handbook = cells(await rowOf("Synced sources", "handbook"));
    expect(handbook[first]).toContain(listTime(FIRST_COMPLETE));
    const { container } = render(<ListTime time={FIRST_COMPLETE} quiet />);
    expect(handbook[first]).toBe(container.textContent);
    expect(cells(await rowOf("Synced sources", "private"))[progress]).toBe("—");
    const older = cells(await rowOf("Synced sources", "older"));
    expect([older[first], older[progress]]).toEqual(["—", "—"]);
  });

  // Fails when a namespace admin's tab, which reads each namespace's list, loses the
  // listing the list's entry carries in its sync block and its progress.
  it("reads a namespace admin's row's progress and first complete listing from the list's entry", async () => {
    asNamespaceAdmin(["team-a"]);
    const listed = entry("orders", listedSync(""), null, { progress: backfill });
    vi.mocked(listKnowledgeSources).mockResolvedValue({
      sources: [listed, entry("handbook", listedSync(FIRST_COMPLETE), null, { progress: admitted })],
      enabled: true,
    });
    vi.mocked(listLiveSources).mockResolvedValue({ sources: [] });
    render(<HealthSources />);
    const columns = [...SYNCED_COLUMNS];
    const [first, progress] = [columns.indexOf("First complete"), columns.indexOf("Progress")];
    const orders = cells(await rowOf("Synced sources", "orders"));
    expect([orders[first], orders[progress]]).toEqual(["—", libraryProgress(listed).row]);
    const handbook = cells(await rowOf("Synced sources", "handbook"));
    expect(handbook[first]).toContain(listTime(FIRST_COMPLETE));
    expect(handbook[progress]).toBe("—");
    expect(listOrgSources).not.toHaveBeenCalled();
  });
});

describe("HealthSources for a namespace admin", () => {
  // Fails when a token the server refuses the org's list (`authz.org_reach`) reads it first:
  // an org admin's token without its own reach, or a platform admin in an org it opened.
  it.each([
    [
      "an org admin's token without its own reach",
      { org: "acme", roles: ["ORG_ADMIN"], reads_org: false, org_reach: false },
    ],
    [
      "a platform admin who opened another org",
      { org: "ops", roles: ["WRITER", "PLATFORM_ADMIN", "ORG_ADMIN"], reads_org: true, org_reach: true },
    ],
  ])("reads the namespaces it administers and never the org's list for %s", async (_, token) => {
    useStore.setState({
      identity: { org: "acme", namespace: "team-a", agent: "loom-ui" },
      whoami: { authenticated: true, subject: "o@example.com", ...token },
      myNamespaces: [grant("team-a")],
    });
    vi.mocked(listKnowledgeSources).mockResolvedValue({ sources: [entry("handbook", {})], enabled: true });
    vi.mocked(listLiveSources).mockResolvedValue({ sources: [] });
    render(<HealthSources />);
    await rowOf("Synced sources", "handbook");
    expect(vi.mocked(listKnowledgeSources).mock.calls.map(([id]) => id)).toEqual([
      { org: "acme", namespace: "team-a" },
    ]);
    expect(listOrgSources).not.toHaveBeenCalled();
  });

  it("lists the active namespaces the caller administers, sorted", () => {
    const whoami = { authenticated: true as const, subject: "n@example.com", org: "acme", roles: ["USER"] };
    const mine = [grant("zeta"), grant("alpha"), { ...grant("pending"), status: "pending" as const }];
    mine.push({ ...grant("viewed"), role: "viewer" });
    expect(administered(whoami, mine, "acme")).toEqual(["alpha", "zeta"]);
    expect(administered(whoami, null, "acme")).toEqual([]);
  });

  // An org admin's own reach covers no repository: its sources are read only by a
  // maintainer.
  it("counts a repository by the repository's own role, never by an admin's reach alone", () => {
    const own = { authenticated: true as const, subject: "o@example.com", org: "acme", roles: ["ORG_ADMIN"] };
    const whoami = { ...own, reads_org: true };
    const mine = Object.assign(
      [
        { ...grant("team"), role: "viewer" as const },
        { ...grant("code-read"), role: "viewer" as const, kind: "code" as const },
        { ...grant("code-kept"), kind: "code" as const },
      ],
      { token_roles_read: true },
    );
    expect(administered(whoami, mine, "acme")).toEqual(["code-kept", "team"]);
  });

  // Fails when the poll reads every namespace Show more loaded, or none past the first page.
  it("reads five namespaces at a time, and each refresh only the first five", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const names = Array.from({ length: 12 }, (_, i) => `ns-${String(i).padStart(2, "0")}`);
    asNamespaceAdmin(names);
    vi.mocked(listKnowledgeSources).mockImplementation(async (id) => ({
      sources: [entry(`${id.namespace}-docs`, {})],
      enabled: true,
    }));
    vi.mocked(listLiveSources).mockResolvedValue({ sources: [] });
    const calls = () =>
      vi.mocked(listKnowledgeSources).mock.calls.length + vi.mocked(listLiveSources).mock.calls.length;
    render(<HealthSources />);
    await rowOf("Synced sources", "ns-04-docs");
    expect(calls()).toBe(2 * NS_PAGE);
    expect(listOrgSources).not.toHaveBeenCalled();
    expect(screen.queryByText("ns-05-docs")).toBeNull();
    await userEvent.click(screen.getByRole("button", { name: "Show more" }));
    await rowOf("Synced sources", "ns-09-docs");
    expect(calls()).toBe(4 * NS_PAGE);
    expect(
      screen.getByText("Rows after the first 5 namespaces refresh when you open this tab again."),
    ).toBeInTheDocument();
    for (const n of [1, 2]) {
      await tick();
      await waitFor(() => expect(calls()).toBe((4 + 2 * n) * NS_PAGE));
      const read = vi
        .mocked(listKnowledgeSources)
        .mock.calls.slice(-NS_PAGE)
        .map(([id]) => id.namespace);
      expect(read).toEqual(names.slice(0, NS_PAGE));
    }
  });

  // Fails when Show more blanks the rows already read, or a namespace that appears before
  // the ones read is left unread.
  it("keeps the rows read while more namespaces load, and reads a namespace as soon as it appears", async () => {
    const names = Array.from({ length: 7 }, (_, i) => `ns-${i + 1}`);
    asNamespaceAdmin(names);
    const held: Record<string, () => void> = {};
    vi.mocked(listKnowledgeSources).mockImplementation(
      (id) =>
        new Promise((resolve) => {
          const answered = () => resolve({ sources: [entry(`${id.namespace}-docs`, {})], enabled: true });
          if (id.namespace === "ns-6" || id.namespace === "ns-7") held[id.namespace] = answered;
          else answered();
        }),
    );
    vi.mocked(listLiveSources).mockResolvedValue({ sources: [] });
    render(<HealthSources />);
    await rowOf("Synced sources", "ns-1-docs");
    await userEvent.click(screen.getByRole("button", { name: "Show more" }));
    await waitFor(() => expect(Object.keys(held)).toEqual(["ns-6", "ns-7"]));
    expect(screen.getByRole("table", { name: "Synced sources" })).toHaveTextContent("ns-5-docs");
    expect(screen.getByText("Reading the sources of 2 more namespaces…")).toBeInTheDocument();
    act(() => {
      held["ns-6"]();
      held["ns-7"]();
    });
    await rowOf("Synced sources", "ns-7-docs");
    expect(screen.queryByText(/Reading the sources of/)).toBeNull();

    // A namespace granted now sorts first: it is read at once, not at the next refresh.
    act(() => {
      useStore.setState({ myNamespaces: [grant("aa-new"), ...names.map(grant)] });
    });
    await rowOf("Synced sources", "aa-new-docs");
    const read = vi.mocked(listKnowledgeSources).mock.calls.map(([id]) => id.namespace);
    expect(read.filter((ns) => ns === "aa-new")).toEqual(["aa-new"]);
    expect(read.filter((ns) => ns === "ns-5")).toEqual(["ns-5"]);
  });

  // Fails when a cell reads a field the namespace's lists do not serve, or drops one they do,
  // or when the live list asks for columns the table does not draw.
  it("maps each entry's state, error, last sync, age, bound, rate, failures, probe, breaker and outcomes, and reads what none holds as a dash", async () => {
    asNamespaceAdmin(["team-a"]);
    const last = ago(2 * 3600_000);
    const probed = ago(60_000);
    vi.mocked(listKnowledgeSources).mockResolvedValue({
      sources: [
        entry(
          "failing",
          {
            status: "failed",
            error: "http_403",
            last_synced_at: last,
            health: "behind",
            last_success_age_s: 14_400,
            lag_bound_s: 10_800,
            failed_counts: { item: 0, dependency: 0, queued: 2 },
            probe: { status: "skipped", at: probed, failures: 0, reason: "budget_unavailable" },
          },
          rate({ declared_rps: 5 }),
        ),
        // An older server's entry: no state, age or bound.
        entry("unsynced", {}),
      ],
      enabled: true,
    });
    const outcomes = { searched: 4, "unavailable:upstream_error": 3 };
    vi.mocked(listLiveSources).mockResolvedValue({
      sources: [
        liveRow("warehouse"),
        liveRow("events", { breaker: "half_open", opened_at: null, outcomes_24h: outcomes }),
      ],
    });
    render(<HealthSources />);
    const failing = cells(await rowOf("Synced sources", "failing"));
    expect(failing[3]).toBe(`${STATE_WORDS.behind}http_403`);
    expect(failing[4]).toContain(listTime(last));
    expect(failing[7]).toBe("4h 0m / 3h 0m · past its bound");
    expect(failing[8]).toBe("5 req/s");
    expect(failing[9]).toBe("2 queued");
    const probeTime = render(<ListTime time={probed} quiet />).container.textContent;
    expect(failing[10]).toBe(`Skipped: rate limit could not be checked · ${probeTime}`);
    expect(cells(await rowOf("Synced sources", "unsynced")).slice(3)).toEqual([
      "—",
      "never",
      "—",
      "—",
      "—",
      "—",
      "—",
      "—",
    ]);
    expect(cells(await rowOf("Live sources", "warehouse"))).toEqual(["team-a", "warehouse", "clickhouse", "—", "—"]);
    expect(cells(await rowOf("Live sources", "events")).slice(3)).toEqual(["Half open", outcomeSummary(outcomes)]);
    expect(screen.queryByText(/live legs at once/)).toBeNull();
    // The columns drawn, and no other: the list reads no operation, budget or pending spec.
    expect(vi.mocked(listLiveSources).mock.calls[0][1]?.fields).toEqual([
      "name",
      "engine",
      "breaker",
      "opened_at",
      "outcomes_24h",
    ]);
  });

  // Fails when the totals count a source of a namespace the caller does not administer, or
  // one the server does not judge: its details are not shown to its namespace's readers, or
  // an older server judges none.
  it("totals the loaded rows of the namespaces the caller administers", async () => {
    asNamespaceAdmin(["team-a"]);
    useStore.setState({ myNamespaces: [grant("team-a"), { ...grant("team-b"), role: "viewer" }] });
    // A source shown to every reader of its namespace, which the server judges.
    const judged = (name: string, status: string) => entry(name, { status, health: "not_syncing" });
    vi.mocked(listKnowledgeSources).mockImplementation(async (id) => ({
      sources:
        id.namespace === "team-a"
          ? [
              judged("handbook", "failed"),
              judged("limited", "rate_limited"),
              judged("faq", "ok"),
              judged("waiting", "dependency_hold"),
              entry("mirror", { status: "failed" }, null, { access: "mirrored" }),
              entry("worker", { status: "failed" }, null, { kind: "mcp", credential_mode: "worker" }),
            ]
          : [judged("theirs", "failed")],
      enabled: true,
    }));
    vi.mocked(listLiveSources).mockResolvedValue({ sources: [] });
    render(<HealthSources />);
    await rowOf("Synced sources", "handbook");
    expect(screen.getByText("6 sources · 2 failing")).toBeInTheDocument();
    expect(vi.mocked(listKnowledgeSources).mock.calls.map(([id]) => id.namespace)).toEqual(["team-a"]);
    expect(screen.queryByText("theirs")).toBeNull();
  });

  // Fails when the namespace path shows a remedy status's raw error in place of its badge.
  it("words a namespace entry's remedy status as its badge and tip", async () => {
    asNamespaceAdmin(["team-a"]);
    const action = "Ask an admin of the upstream account to turn the API back on.";
    vi.mocked(listKnowledgeSources).mockResolvedValue({
      sources: [
        entry("off", {
          status: "upstream_disabled",
          error: "the upstream API is turned off (accessnotconfigured)",
          disabled: { reason: "accessnotconfigured", action, at: ago(60_000) },
        }),
        entry("budget", { status: "upstream_budget_unavailable", error: "upstream_budget_unavailable" }),
        entry("failing", { status: "failed", error: "http_500" }),
      ],
      enabled: true,
    });
    vi.mocked(listLiveSources).mockResolvedValue({ sources: [] });
    render(<HealthSources />);
    expect(cells(await rowOf("Synced sources", "off"))[3]).toBe(`—Upstream API turned off${action}`);
    const budget = cells(await rowOf("Synced sources", "budget"))[3];
    expect(budget).toContain("Waiting to sync");
    expect(budget).not.toContain("upstream_budget_unavailable");
    expect(cells(await rowOf("Synced sources", "failing"))[3]).toBe("—http_500");
  });

  it("names a namespace entry's channel or project behind longest after its detail line", async () => {
    asNamespaceAdmin(["team-a"]);
    const failed = "listing: a container could not be read";
    vi.mocked(listKnowledgeSources).mockResolvedValue({
      sources: [
        entry("chat", { health: "behind", error: failed, containers_total: 2, lagging_container: "design" }, null, {
          kind: "slack",
        }),
        entry("tracker", { health: "behind", containers_total: 1, lagging_container: "0b6d7a52" }, null, {
          kind: "linear",
        }),
        entry("handbook", { health: "current", lagging_container: "" }),
      ],
      enabled: true,
    });
    vi.mocked(listLiveSources).mockResolvedValue({ sources: [] });
    render(<HealthSources />);
    expect(cells(await rowOf("Synced sources", "chat"))[3]).toBe(`${STATE_WORDS.behind}${failed}Behind: design`);
    const tracker = cells(await rowOf("Synced sources", "tracker"))[3];
    expect(tracker).toBe(`${STATE_WORDS.behind}Behind: project 0b6d7a52`);
    expect(cells(await rowOf("Synced sources", "handbook"))[3]).toBe(STATE_WORDS.current);
  });

  // Fails when a namespace past the live list's page drops its other sources without a word.
  it("names a namespace whose live list answered a full page", async () => {
    asNamespaceAdmin(["team-a", "team-b"]);
    vi.mocked(listKnowledgeSources).mockResolvedValue({ sources: [], enabled: true });
    vi.mocked(listLiveSources).mockImplementation(async (id) => ({
      sources: Array.from({ length: id.namespace === "team-b" ? LIVE_SOURCES_MAX : 1 }, (_, i) =>
        liveRow(`${id.namespace}-${i}`),
      ),
    }));
    render(<HealthSources />);
    await rowOf("Live sources", "team-b-999");
    expect(
      screen.getByText(`Only the first ${LIVE_SOURCES_MAX} live sources of team-b are shown.`),
    ).toBeInTheDocument();
  });

  it("hides the live table with a line where the server does not list live sources", async () => {
    asNamespaceAdmin(["team-a"]);
    vi.mocked(listKnowledgeSources).mockResolvedValue({ sources: [entry("handbook", {})], enabled: true });
    vi.mocked(listLiveSources).mockRejectedValue(new ApiError({ status: 404, code: "UNKNOWN_OP", message: "" }));
    render(<HealthSources />);
    await rowOf("Synced sources", "handbook");
    expect(await screen.findByText("This server does not list live sources yet.")).toBeInTheDocument();
    expect(screen.queryByRole("table", { name: "Live sources" })).toBeNull();
  });

  it("names the namespaces whose read failed and keeps the others' rows", async () => {
    asNamespaceAdmin(["team-a", "team-b"]);
    vi.mocked(listKnowledgeSources).mockImplementation(async (id) => {
      if (id.namespace === "team-b") throw new ApiError({ status: 503, code: "", message: "", requestId: "req-9" });
      return { sources: [entry("handbook", {})], enabled: true };
    });
    vi.mocked(listLiveSources).mockResolvedValue({ sources: [] });
    render(<HealthSources />);
    await rowOf("Synced sources", "handbook");
    // team-b shows no rows, so the line names no read time.
    const line = (await screen.findByText(/^Couldn't read the sources of team-b/)).closest("[role=status]");
    expect(line).toHaveTextContent("Request id req-9.");
    expect(line).not.toHaveTextContent("Showing the read from");
    expect(screen.queryByRole("alert")).toBeNull();
  });

  // Fails when the line dates a failed namespace's rows by a newer read of another one.
  it("dates the rows a failed namespace still shows by that namespace's own read", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    asNamespaceAdmin(["team-a", "team-b"]);
    let readsOfB = 0;
    vi.mocked(listKnowledgeSources).mockImplementation(async (id) => {
      if (id.namespace === "team-b" && ++readsOfB > 1) throw new ApiError({ status: 503, code: "", message: "" });
      return { sources: [entry(`${id.namespace}-docs`, {})], enabled: true };
    });
    vi.mocked(listLiveSources).mockResolvedValue({ sources: [] });
    render(<HealthSources />);
    await rowOf("Synced sources", "team-b-docs");
    const firstRead = Date.now();
    await tick();
    const line = (await screen.findByText(/couldn't read the sources of team-b/)).closest("[role=status]");
    const shown = line?.querySelector("time")?.getAttribute("dateTime") ?? "";
    expect(Date.parse(shown)).toBeLessThanOrEqual(firstRead);
    expect(screen.getByText("team-b-docs")).toBeInTheDocument();
  });

  // Fails when a namespace's older read, answering last, overwrites its newer answer.
  it("keeps a namespace's latest answer when an older read of it fails later", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    asNamespaceAdmin(["team-a", "team-b"]);
    const down = () => new ApiError({ status: 503, code: "", message: "" });
    let late: (e: unknown) => void = () => {};
    let reads = 0;
    vi.mocked(listKnowledgeSources).mockImplementation((id) => {
      if (id.namespace === "team-a") return Promise.resolve({ sources: [entry("handbook", {})], enabled: true });
      reads += 1;
      if (reads === 1) return Promise.reject(down());
      // The poll's read of team-b, answered after Retry's.
      if (reads === 2) return new Promise((_, reject) => (late = reject));
      return Promise.resolve({ sources: [entry("faq", {})], enabled: true });
    });
    vi.mocked(listLiveSources).mockResolvedValue({ sources: [] });
    render(<HealthSources />);
    await screen.findByText(/^Couldn't read the sources of team-b/);
    await tick();
    await waitFor(() => expect(reads).toBe(2));
    await userEvent.click(screen.getByRole("button", { name: "Retry" }));
    await rowOf("Synced sources", "faq");
    await act(async () => late(down()));
    await rowOf("Synced sources", "handbook");
    expect(screen.queryByText(/couldn't read the sources/i)).toBeNull();
    expect(screen.getByText("faq")).toBeInTheDocument();
  });
});

describe("Retry failed on a source row", () => {
  const counts = { item: 3, dependency: 12, queued: 0 };
  const menu = (name: string) => screen.findByRole("button", { name: `Retry failed items of ${name}` });

  // Fails when the menu offers a class with no failed items, or when it shows on a row
  // whose namespace the caller does not administer.
  it("offers one entry per class with failures, on the org path, to an admin of the row's namespace", async () => {
    asOrgAdmin();
    answer(() =>
      page({
        sources: [
          synced({ name: "handbook", failed_counts: counts }),
          synced({ name: "wiki", failed_counts: { item: 0, dependency: 4, queued: 0 } }),
          synced({ name: "other", failed_counts: counts, can_retry: false }),
          synced({ name: "clean", failed_counts: { item: 0, dependency: 0, queued: 5 } }),
          // An answer from a server a release behind carries no counts.
          synced({ name: "older" }),
        ],
      }),
    );
    render(<HealthSources />);
    await userEvent.click(await menu("handbook"));
    expect((await screen.findAllByRole("menuitem")).map((m) => m.textContent)).toEqual([
      "Dependency failures (12)",
      "Item failures (3)",
    ]);
    await userEvent.keyboard("{Escape}");
    await userEvent.click(await menu("wiki"));
    expect((await screen.findAllByRole("menuitem")).map((m) => m.textContent)).toEqual(["Dependency failures (4)"]);
    expect(screen.queryByRole("button", { name: "Retry failed items of other" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Retry failed items of clean" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Retry failed items of older" })).toBeNull();
  });

  // Fails when the request sends `full`, names another class, or the toast miscounts.
  it("re-queues the chosen class with sync_now retry and says how many items", async () => {
    asOrgAdmin();
    answer(() => page({ sources: [synced({ name: "handbook", failed_counts: counts })] }));
    vi.mocked(syncKnowledgeSourceNow).mockResolvedValue({
      name: "handbook",
      enabled: true,
      requeued: { dependency: 12 },
    });
    render(<HealthSources />);
    await userEvent.click(await menu("handbook"));
    await userEvent.click(await screen.findByRole("menuitem", { name: "Dependency failures (12)" }));
    await waitFor(() =>
      expect(syncKnowledgeSourceNow).toHaveBeenCalledWith(
        { org: "acme", namespace: "team-a" },
        "handbook",
        false,
        false,
        ["dependency"],
      ),
    );
    expect(toast).toHaveBeenCalledWith("12 items will be tried again in the next full sync of handbook");
  });

  it("says 1 item for one, and names a server that did not read retry", async () => {
    asOrgAdmin();
    answer(() =>
      page({ sources: [synced({ name: "handbook", failed_counts: { item: 1, dependency: 0, queued: 0 } })] }),
    );
    vi.mocked(syncKnowledgeSourceNow).mockResolvedValueOnce({ name: "handbook", enabled: true, requeued: { item: 1 } });
    render(<HealthSources />);
    await userEvent.click(await menu("handbook"));
    await userEvent.click(await screen.findByRole("menuitem", { name: "Item failures (1)" }));
    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith("1 item will be tried again in the next full sync of handbook"),
    );
    vi.mocked(syncKnowledgeSourceNow).mockResolvedValueOnce({
      name: "handbook",
      enabled: true,
      ignored_args: ["retry"],
    });
    await userEvent.click(await menu("handbook"));
    await userEvent.click(await screen.findByRole("menuitem", { name: "Item failures (1)" }));
    await waitFor(() =>
      expect(toast).toHaveBeenLastCalledWith(
        "This server does not retry by failure class yet; a plain sync of handbook was requested.",
        "info",
      ),
    );
  });

  // Fails when a second click can send while the first call runs, or a refusal is silent.
  it("disables the menu while the call runs and toasts a refusal", async () => {
    asOrgAdmin();
    answer(() => page({ sources: [synced({ name: "handbook", failed_counts: counts })] }));
    let refuse: (e: unknown) => void = () => {};
    vi.mocked(syncKnowledgeSourceNow).mockImplementation(
      () =>
        new Promise((_, reject) => {
          refuse = reject;
        }),
    );
    render(<HealthSources />);
    await userEvent.click(await menu("handbook"));
    await userEvent.click(await screen.findByRole("menuitem", { name: "Item failures (3)" }));
    const busy = await screen.findByRole("button", { name: "Retrying… failed items of handbook" });
    expect(busy).toBeDisabled();
    expect(busy.textContent).toBe("Retrying…");
    const err = new ApiError({ status: 403, code: "FORBIDDEN", message: "no" });
    await act(async () => refuse(err));
    await waitFor(() => expect(toastError).toHaveBeenCalledWith("Couldn't retry the failed items of handbook", err));
    expect(await menu("handbook")).toBeEnabled();
  });

  // Fails when the namespace path drops `sync.failed_counts` or reads another namespace.
  it("reads the counts from sync.failed_counts on the namespace path", async () => {
    asNamespaceAdmin(["team-b"]);
    vi.mocked(listKnowledgeSources).mockResolvedValue({
      sources: [entry("handbook", { failed_counts: counts })],
      enabled: true,
    });
    vi.mocked(listLiveSources).mockResolvedValue({ sources: [] });
    vi.mocked(syncKnowledgeSourceNow).mockResolvedValue({ name: "handbook", enabled: true, requeued: { item: 3 } });
    render(<HealthSources />);
    await userEvent.click(await menu("handbook"));
    await userEvent.click(await screen.findByRole("menuitem", { name: "Item failures (3)" }));
    await waitFor(() =>
      expect(syncKnowledgeSourceNow).toHaveBeenCalledWith(
        { org: "acme", namespace: "team-b" },
        "handbook",
        false,
        false,
        ["item"],
      ),
    );
  });
});

const duplicate = (over: Partial<OrgDuplicateRow> = {}): OrgDuplicateRow => ({
  namespace: "col-company",
  name: "wiki",
  kind: "notion",
  tenant: "notion:ws1",
  access: "namespace",
  duplicate_reason: "",
  others: [{ namespace: "col-team", name: "wiki", duplicate_reason: "" }],
  hidden: 1,
  ...over,
});

const dryRun = (over: Partial<ConsolidateAnswer> = {}): ConsolidateAnswer => ({
  org: "acme",
  survivor: { namespace: "col-company", name: "wiki" },
  dry_run: true,
  retiring: [],
  losing_reach: ["person:bo"],
  losing_reach_truncated: false,
  losing_reach_count: 1,
  offers: [],
  preview_sha256: "a".repeat(64),
  counts_withheld: false,
  ...over,
});

const retiringRow = (over: Partial<ConsolidateRetiring> = {}): ConsolidateRetiring => ({
  namespace: "col-team",
  name: "wiki",
  items: 2,
  shared: 2,
  only_here: 0,
  only_here_named: [],
  only_here_named_truncated: false,
  labelled_rows: 0,
  labelled_rows_truncated: false,
  decisions: 0,
  decisions_kept: 0,
  extendable: false,
  outcome: "retire",
  done: false,
  ...over,
});

const offer = (over: Partial<ConsolidateOffer> = {}): ConsolidateOffer => ({
  namespace: "col-company",
  subject: "group:team",
  role: "viewer",
  keeps: 1,
  opens: [{ namespace: "col-eng", name: "notes", items: 3 }],
  opens_truncated: false,
  renewal: { renewals: [], renewals_truncated: false, preview_sha256: "b".repeat(64) },
  ...over,
});

/** Opens Consolidate… on the one duplicate row and waits for its dry run. */
async function openConsolidate(first: ConsolidateAnswer) {
  asOrgAdmin();
  answer(
    () => page(),
    undefined,
    () => page({ duplicates: [duplicate()] }),
  );
  vi.mocked(consolidateSources).mockResolvedValueOnce(first);
  render(<HealthSources />);
  const table = await screen.findByRole("table", { name: "Duplicates" });
  await userEvent.click(within(table).getByRole("button", { name: "Consolidate…" }));
  return screen.findByRole("dialog");
}

describe("Health → Sources → Duplicates", () => {
  beforeEach(() => {
    vi.mocked(listOrgSources).mockReset();
    vi.mocked(listKnowledgeSources).mockReset();
    vi.mocked(listLiveSources).mockReset();
    vi.mocked(consolidateSources).mockReset();
    vi.mocked(createGrant).mockReset();
    vi.mocked(confirmAction).mockReset();
  });
  afterEach(() => cleanup());

  it("lists an org admin's duplicate registrations with Consolidate…", async () => {
    asOrgAdmin();
    answer(
      () => page({ sources: [synced()] }),
      undefined,
      () =>
        page({
          duplicates: [
            duplicate(),
            duplicate({
              namespace: "col-team",
              others: [],
              hidden: 0,
              duplicate_reason: "segmentation",
            }),
          ],
        }),
    );
    render(<HealthSources />);
    const table = await screen.findByRole("table", { name: "Duplicates" });
    expect(headers(table)).toEqual([...DUPLICATE_COLUMNS]);
    const row = within(table).getByText("col-company").closest("tr") as HTMLElement;
    expect(cells(row).slice(0, 6)).toEqual([
      "col-company",
      "wiki",
      "Notion",
      "Collection-wide",
      "col-team/wiki, 1 more in namespaces you do not read",
      "—",
    ]);
    expect(within(row).getByRole("button", { name: "Consolidate…" })).toBeTruthy();
    const kept = within(table).getByText("segmentation").closest("tr") as HTMLElement;
    expect(within(kept).queryByRole("button", { name: "Consolidate…" })).toBeNull();
    expect(orgCalls("duplicates")[0][0]).toMatchObject({ org: "acme", rows: "duplicates" });
  });

  it("runs the dry run when Consolidate… opens", async () => {
    asOrgAdmin();
    answer(
      () => page(),
      undefined,
      () => page({ duplicates: [duplicate()] }),
    );
    vi.mocked(consolidateSources).mockResolvedValue(dryRun());
    render(<HealthSources />);
    const table = await screen.findByRole("table", { name: "Duplicates" });
    await userEvent.click(within(table).getByRole("button", { name: "Consolidate…" }));
    expect(await screen.findByText(/^1 person would lose reach: person:bo\.$/)).toBeTruthy();
    expect(vi.mocked(consolidateSources).mock.calls[0][0]).toEqual({
      org: "acme",
      survivor: { namespace: "col-company", name: "wiki" },
      retiring: [{ namespace: "col-team", name: "wiki" }],
      dry_run: true,
    });
  });

  // The table refreshes every 30 s under the open dialog: its dry run must not run again,
  // or an answer landing during a confirm would replace the confirm's.
  it("runs no second dry run when the table refreshes under the open dialog", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    asOrgAdmin();
    answer(
      () => page(),
      undefined,
      () => page({ duplicates: [duplicate()] }),
    );
    vi.mocked(consolidateSources).mockResolvedValue(dryRun());
    render(<HealthSources />);
    const table = await screen.findByRole("table", { name: "Duplicates" });
    fireEvent.click(within(table).getByRole("button", { name: "Consolidate…" }));
    await screen.findByText(/would lose reach/);
    const reads = orgCalls("duplicates").length;
    await tick();
    await tick();
    await waitFor(() => expect(orgCalls("duplicates").length).toBeGreaterThan(reads));
    expect(consolidateSources).toHaveBeenCalledTimes(1);
  });

  it("retires only the registrations kept with no reason until the admin picks another", async () => {
    asOrgAdmin();
    const others = [
      { namespace: "col-team", name: "wiki", duplicate_reason: "" },
      { namespace: "col-ops", name: "wiki", duplicate_reason: "segmentation" },
    ];
    answer(
      () => page(),
      undefined,
      () => page({ duplicates: [duplicate({ others, hidden: 0 })] }),
    );
    vi.mocked(consolidateSources).mockResolvedValue(dryRun({ losing_reach: [], losing_reach_count: 0 }));
    render(<HealthSources />);
    const table = await screen.findByRole("table", { name: "Duplicates" });
    await userEvent.click(within(table).getByRole("button", { name: "Consolidate…" }));
    await screen.findByText("No reader of a retiring copy loses reach.");
    expect(vi.mocked(consolidateSources).mock.calls[0][0].retiring).toEqual([{ namespace: "col-team", name: "wiki" }]);
    const kept = screen.getByRole("checkbox", {
      name: "Retire col-ops/wiki (kept because: segmentation)",
    });
    expect(kept).not.toBeChecked();
    await userEvent.click(kept);
    await waitFor(() => expect(consolidateSources).toHaveBeenCalledTimes(2));
    expect(vi.mocked(consolidateSources).mock.calls[1][0].retiring).toEqual([
      { namespace: "col-team", name: "wiki" },
      { namespace: "col-ops", name: "wiki" },
    ]);
  });

  // Fails when the confirm is sent without a prompt, without the dry run's hash or with
  // other values than the dry run's, or when a dry run follows it.
  it("confirms with the dry run's hash after a prompt and runs no dry run after", async () => {
    const dialog = await openConsolidate(dryRun({ retiring: [retiringRow()] }));
    await within(dialog).findByText(/^1 person would lose reach/);
    vi.mocked(confirmAction).mockResolvedValue(true);
    vi.mocked(consolidateSources).mockResolvedValueOnce(
      dryRun({
        dry_run: false,
        preview_sha256: "",
        losing_reach: [],
        losing_reach_count: 0,
        retiring: [retiringRow({ done: true })],
      }),
    );
    await userEvent.click(within(dialog).getByRole("button", { name: "Consolidate" }));
    expect(await within(dialog).findByText("Done.")).toBeTruthy();
    expect(vi.mocked(confirmAction).mock.calls[0][0]).toMatchObject({
      title: "Consolidate into col-company/wiki?",
      message: "1 person would lose reach: person:bo. Registrations retired go with their copies.",
    });
    expect(consolidateSources).toHaveBeenCalledTimes(2);
    expect(vi.mocked(consolidateSources).mock.calls[1][0]).toEqual({
      org: "acme",
      survivor: { namespace: "col-company", name: "wiki" },
      retiring: [{ namespace: "col-team", name: "wiki" }],
      dry_run: false,
      preview_sha256: "a".repeat(64),
    });
    expect(within(dialog).queryByText(/lose reach|loses reach/)).toBeNull();
  });

  // Fails when an offered grant is created without a prompt naming who it opens what to,
  // without its renewal's hash, or when no dry run follows it; and when a declined prompt
  // grants anything.
  it("grants an offer after a prompt, then runs the dry run again", async () => {
    const dialog = await openConsolidate(dryRun({ offers: [offer()] }));
    vi.mocked(confirmAction).mockResolvedValueOnce(false);
    await userEvent.click(await within(dialog).findByRole("button", { name: "Grant" }));
    expect(createGrant).not.toHaveBeenCalled();
    expect(vi.mocked(confirmAction).mock.calls[0][0]).toMatchObject({
      title: "Grant group:team reader on col-company?",
      message: "group:team will read col-company and every collection under it, which hold col-eng/notes (3 items).",
    });
    vi.mocked(confirmAction).mockResolvedValueOnce(true);
    vi.mocked(consolidateSources).mockResolvedValueOnce(dryRun({ losing_reach: [], losing_reach_count: 0 }));
    await userEvent.click(within(dialog).getByRole("button", { name: "Grant" }));
    expect(await within(dialog).findByText("No reader of a retiring copy loses reach.")).toBeTruthy();
    expect(vi.mocked(createGrant).mock.calls[0]).toEqual([
      { org: "acme", namespace: "col-company" },
      "group:team",
      "viewer",
      { previewSha256: "b".repeat(64) },
    ]);
    expect(consolidateSources).toHaveBeenCalledTimes(2);
    expect(vi.mocked(consolidateSources).mock.calls[1][0].dry_run).toBe(true);
  });

  // Fails when a dry run that could not check a namespace for its caller, and so lists
  // none of that namespace's sources under an offer (`identity: source_opens_unverified`),
  // shows the offers without saying so, or when a dry run that carries another note alone
  // says so.
  it("says a grant may open more sources than listed when the dry run could not check a namespace", async () => {
    const unverified =
      "Loom couldn't check whether you can read every namespace, so a grant may open more sources than listed. Reopen this dialog to retry.";
    const dialog = await openConsolidate(
      dryRun({ offers: [offer()], degraded: ["identity: source_opens_unverified"] }),
    );
    expect(await within(dialog).findByText(unverified)).toBeTruthy();
    vi.mocked(confirmAction).mockResolvedValueOnce(true);
    vi.mocked(consolidateSources).mockResolvedValueOnce(
      dryRun({ offers: [offer({ subject: "person:cy" })], degraded: ["knowledge: mirror_unread"] }),
    );
    await userEvent.click(within(dialog).getByRole("button", { name: "Grant" }));
    expect(await within(dialog).findByText(/^Grant person:cy reader on col-company/)).toBeTruthy();
    expect(within(dialog).queryByText(unverified)).toBeNull();
  });

  it("shows no count and offers no confirm when the admin's labels may hide a copy", async () => {
    const dialog = await openConsolidate(
      dryRun({
        counts_withheld: true,
        preview_sha256: "",
        retiring: [
          retiringRow({
            items: null,
            shared: null,
            only_here: null,
            only_here_named_truncated: null,
            labelled_rows: null,
            labelled_rows_truncated: null,
            outcome: null,
          }),
        ],
        offers: [offer({ opens: [{ namespace: "col-eng", name: "notes", items: null }] })],
      }),
    );
    expect(
      await within(dialog).findByText(
        "col-team/wiki: counts withheld; retired, or kept as you chose for items only it holds.",
      ),
    ).toBeTruthy();
    expect(within(dialog).getByText(/Your labels may hide copies these registrations count/)).toBeTruthy();
    expect(within(dialog).queryByText(/read per item/)).toBeNull();
    expect(within(dialog).getByText(/Also opens col-eng\/notes\./)).toBeTruthy();
    expect(within(dialog).getByRole("button", { name: "Consolidate" }).hasAttribute("disabled")).toBe(true);
  });

  // Fails when a dry run withheld because a registration is read per item that answers a
  // hash offers no confirm, or the confirm sends other than that hash with no option, or
  // its prompt does not say Loom counted none of the copies.
  it("retires the registrations without counts when a dry run read per item answers a hash", async () => {
    const withheld = { items: null, shared: null, only_here: null, only_here_named_truncated: null };
    const dialog = await openConsolidate(
      dryRun({
        counts_withheld: true,
        read_per_item: true,
        retiring: [retiringRow({ ...withheld, labelled_rows: null, labelled_rows_truncated: null })],
      }),
    );
    const line = await within(dialog).findByText(/Consolidate still retires each registration picked/);
    expect(line.textContent).toContain("grant the readers listed above who lose reach first");
    expect(line.textContent).toContain("move to the survivor's copies");
    expect(line.textContent).toContain("served to nobody and listed label_item_gone");
    expect(within(dialog).queryByText(/To finish by hand/)).toBeNull();
    vi.mocked(confirmAction).mockResolvedValue(true);
    vi.mocked(consolidateSources).mockResolvedValueOnce(
      dryRun({
        dry_run: false,
        counts_withheld: true,
        read_per_item: true,
        preview_sha256: "",
        losing_reach: [],
        losing_reach_count: 0,
        retiring: [retiringRow({ ...withheld, labelled_rows: null, labelled_rows_truncated: null, done: true })],
      }),
    );
    await userEvent.click(within(dialog).getByRole("button", { name: "Consolidate" }));
    expect(await within(dialog).findByText("Done.")).toBeTruthy();
    expect(vi.mocked(confirmAction).mock.calls[0][0]).toMatchObject({
      message:
        "1 person would lose reach: person:bo. Registrations retired go with their copies. Loom counted none of their copies.",
    });
    expect(vi.mocked(consolidateSources).mock.calls[1][0]).toEqual({
      org: "acme",
      survivor: { namespace: "col-company", name: "wiki" },
      retiring: [{ namespace: "col-team", name: "wiki" }],
      dry_run: false,
      preview_sha256: "a".repeat(64),
    });
    expect(within(dialog).queryByText(/Consolidate still retires/)).toBeNull();
  });

  it("gives the steps that finish it by hand when a dry run read per item answers no hash", async () => {
    const withheld = { items: null, shared: null, only_here: null, only_here_named_truncated: null };
    const dialog = await openConsolidate(
      dryRun({
        counts_withheld: true,
        read_per_item: true,
        preview_sha256: "",
        retiring: [retiringRow({ ...withheld, labelled_rows: null, labelled_rows_truncated: null })],
      }),
    );
    const rule = await within(dialog).findByText(
      /A server that consolidates without counts does so only with neither option set/,
    );
    expect(rule.textContent).toContain("retires a registration read per item only into a survivor read per item");
    expect(within(dialog).queryByText(/Consolidate still retires/)).toBeNull();
    const steps = within(dialog).getByText(/To finish by hand/);
    expect(steps.textContent).toContain("knowledge.source.update with add_items");
    expect(steps.textContent).toContain("remove the duplicate with its documents (knowledge.source.remove)");
    expect(steps.textContent).toContain("knowledge.source.update with duplicate_reason");
    expect(steps.textContent).toContain("grant the readers listed above who lose reach first");
    expect(steps.textContent).toContain("to a survivor that reads an item list");
    expect(steps.textContent).toContain("served to nobody and listed label_item_gone");
    expect(within(dialog).queryByText(/Your labels may hide copies/)).toBeNull();
    expect(within(dialog).getByRole("button", { name: "Consolidate" }).hasAttribute("disabled")).toBe(true);
  });

  it("says to retry when the dry run could not read the admin's labels", async () => {
    const withheld = { items: null, shared: null, only_here: null, only_here_named_truncated: null };
    const dialog = await openConsolidate(
      dryRun({
        counts_withheld: true,
        preview_sha256: "",
        retiring: [retiringRow({ ...withheld, labelled_rows: null, labelled_rows_truncated: null })],
        degraded: ["knowledge.source.consolidate: label_scope_unread (LabelStateUnavailable)"],
      }),
    );
    expect(
      await within(dialog).findByText(
        "Loom couldn't read your labels, so it shows no counts and you can't consolidate yet. Reopen this dialog to retry.",
      ),
    ).toBeTruthy();
    expect(within(dialog).queryByText(/Your labels may hide copies/)).toBeNull();
    expect(within(dialog).getByRole("button", { name: "Consolidate" }).hasAttribute("disabled")).toBe(true);
  });

  it("names the bound when the org holds more removal entries than the server reads", async () => {
    const withheld = { items: null, shared: null, only_here: null, only_here_named_truncated: null };
    const dialog = await openConsolidate(
      dryRun({
        counts_withheld: true,
        preview_sha256: "",
        retiring: [retiringRow({ ...withheld, labelled_rows: null, labelled_rows_truncated: null })],
        degraded: ["knowledge.source.consolidate: label_removals_past_bound (LOOM_LABEL_REMOVALS_MAX)"],
      }),
    );
    expect(
      await within(dialog).findByText(
        "The organization holds more label removal entries than LOOM_LABEL_REMOVALS_MAX, so Loom shows no counts and no one can consolidate these registrations until it holds fewer entries, or an operator raises LOOM_LABEL_REMOVALS_MAX above them.",
      ),
    ).toBeTruthy();
    expect(within(dialog).queryByText(/Your labels may hide copies/)).toBeNull();
    expect(within(dialog).queryByText(/Reopen this dialog to retry/)).toBeNull();
    expect(within(dialog).getByRole("button", { name: "Consolidate" }).hasAttribute("disabled")).toBe(true);
  });

  it("counts everyone apart from the people it names", async () => {
    const dialog = await openConsolidate(
      dryRun({
        losing_reach: ["everyone", "person:bo"],
        losing_reach_count: 40,
        losing_reach_truncated: false,
      }),
    );
    expect(await within(dialog).findByText("40 people would lose reach: everyone in the org, person:bo.")).toBeTruthy();
  });

  it("shows no Duplicates table on a server that does not list them", async () => {
    asOrgAdmin();
    answer(
      () => page({ sources: [synced()] }),
      undefined,
      () => {
        throw new ApiError({
          status: 422,
          code: "VALIDATION_FAILED",
          message: "rows: unknown value",
          detail: { code: "VALIDATION_FAILED", errors: [{ loc: ["rows"] }] },
        });
      },
    );
    render(<HealthSources />);
    await syncedTable();
    await liveTable();
    await waitFor(() => expect(orgCalls("duplicates")).toHaveLength(1));
    expect(screen.queryByRole("table", { name: "Duplicates" })).toBeNull();
    expect(screen.queryByText("Duplicates")).toBeNull();
  });

  // Fails when a 422 that names no `rows` value, which an older server's refusal names,
  // hides the Duplicates table rather than showing its error.
  it("shows another refusal of the duplicates read as the table's error", async () => {
    asOrgAdmin();
    answer(
      () => page({ sources: [synced()] }),
      undefined,
      () => {
        throw new ApiError({
          status: 422,
          code: "VALIDATION_FAILED",
          message: "page_size: too large",
          detail: { code: "VALIDATION_FAILED", errors: [{ loc: ["page_size"] }] },
        });
      },
    );
    render(<HealthSources />);
    await syncedTable();
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("Couldn't load duplicates");
    expect(screen.getByText("Duplicates")).toBeTruthy();
  });

  it("shows a collection admin no Duplicates table", async () => {
    asNamespaceAdmin(["col-team"]);
    vi.mocked(listKnowledgeSources).mockResolvedValue({
      sources: [entry("handbook", {})],
      enabled: true,
    });
    vi.mocked(listLiveSources).mockResolvedValue({ sources: [] });
    render(<HealthSources />);
    await syncedTable();
    expect(screen.queryByRole("table", { name: "Duplicates" })).toBeNull();
    expect(listOrgSources).not.toHaveBeenCalled();
  });
});
