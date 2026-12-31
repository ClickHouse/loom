// One source's contract on the Library's three surfaces: its Contract section, its row in
// the Sources list and its Catalogue card print the same words and link pattern check,
// before Qualify and once its report has landed. The answers are served at `post`, so
// `knowledge.source.list`, `knowledge.source.inspect` and `knowledge.catalog` carry the
// one contract the fake server holds.
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { post } from "../api";
import type { CatalogCard, ContractView } from "../api/catalog";
import fixture from "../api/catalog.fixture.json";
import { ApiError } from "../lib/errors";
import { listTimeTitle } from "../lib/format";
import type { KnowledgeSource } from "../lib/knowledgeSources";
import { useStore } from "../lib/state";
import { act, cleanup, render, screen, waitFor, within } from "../test/rtl";
import { SourcesList } from "./SourcesList";

vi.mock("../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api")>()),
  post: vi.fn(),
}));

const AT = "2026-12-01T09:30:00Z";
const LATER = "2026-12-02T09:30:00Z";
const PATTERN = "https://tracker.example.com/i/{id}";
const FAILED = "link_pattern:no_match (fixture issue-7.json)";

function contract(over: Partial<ContractView>): ContractView {
  const rung = { name: "cache", days: null, ttl_s: 900 };
  return {
    version: 2,
    engine: "worker",
    spec_digest: "a".repeat(64),
    words: {},
    lag_bounds: { content_s: 900, permissions_s: 3600, discoverability_s: 3600, deletion_s: 86400 },
    terms: { storage: "allowed", bounded_days: null, note: "" },
    credential_mode: "service",
    data_sets: [
      {
        name: "documents",
        mode: { computed: rung, capability_ceiling: rung, terms_ceiling: rung, admin_choice: null, missing: [] },
      },
    ],
    deletion_lag_action: "",
    qualification: { stage: "live", api_version: "2024-06", ran_at: AT, requalify: false },
    qualify_requested_at: null,
    link_pattern: null,
    revision: null,
    ...over,
  };
}

/** Before Qualify: one word proven, one not, and the link pattern's check failed. */
const BEFORE = contract({
  words: {
    listing: { declared: true, proven: true, proven_at: AT, reason: "" },
    search: { declared: false, proven: false, proven_at: null, reason: "" },
    list_changes: { declared: true, proven: false, proven_at: null, reason: "cursor_gap" },
  },
  link_pattern: { pattern: PATTERN, proven: false, proven_at: null, reason: FAILED },
});
/** The report Qualify asked for: both words and the link pattern proven. */
const AFTER = contract({
  words: {
    listing: { declared: true, proven: true, proven_at: LATER, reason: "" },
    search: { declared: false, proven: false, proven_at: null, reason: "" },
    list_changes: { declared: true, proven: true, proven_at: LATER, reason: "" },
  },
  link_pattern: { pattern: PATTERN, proven: true, proven_at: LATER, reason: "" },
  qualification: { stage: "live", api_version: "2024-06", ran_at: LATER, requalify: false },
});

const SOURCE: KnowledgeSource = {
  name: "tracker",
  kind: "mcp",
  credential_mode: "worker",
  access: "namespace",
  config: {},
  created_by: "alice",
  created_at: "2026-11-01T00:00:00Z",
  worker_subject: "sa:fleet:scout",
  managed_by: "alice",
  items: [{ id: "page-1" }],
  paused: false,
  sync: {
    requested_at: "",
    last_synced_at: AT,
    status: "ok",
    documents_seen: 3,
    changed: 3,
    removed: 0,
    unconverted: 0,
    unconverted_reasons: {},
    skipped: 0,
    error: "",
  },
};

// The contract the fake server holds: a recorded Qualify lands its report.
let served: ContractView;

function serve(path: string, body: { fields?: string[] }): unknown {
  switch (path) {
    case "/v1/knowledge.source.list":
      return { enabled: true, sources: [{ ...SOURCE, contract: served }] };
    case "/v1/knowledge.source.inspect":
      return { ...SOURCE, contract: served, documents: [] };
    case "/v1/knowledge.catalog": {
      // The card's words are its contract's, as the server fills them; the contract itself
      // comes only to a read that names it in `fields`.
      const card: CatalogCard = {
        ...fixture.admin.sources[0],
        name: "tracker",
        items: [],
        capabilities: served.words,
        contract: body.fields?.includes("contract") ? served : null,
      };
      return { sources: [card], repository_sets: [], pushed_sets: [], summary: [], next: null };
    }
    case "/v1/knowledge.source.sync_now":
      served = AFTER;
      return { name: "tracker", enabled: true };
    default:
      throw new ApiError({ status: 404, code: "UNKNOWN_OP", message: "unknown operation" });
  }
}

/** The words and link pattern line each surface prints. */
interface Printed {
  words: string[];
  link: string;
}

/** The Contract section: each claimed word's row as "<label>: <state>", and its link
 *  pattern's check without the pattern, which the row leaves out. */
function section(): Printed {
  const region = screen.getByRole("region", { name: "Contract" });
  const rows = within(within(region).getByRole("table", { name: "Capability words" }))
    .getAllByRole("row")
    .slice(1)
    .map((row) => [...row.children].map((cell) => cell.textContent).join(": "));
  const link = within(region).getByText("Link pattern").nextElementSibling?.textContent ?? "";
  expect(link.startsWith(`${PATTERN} `)).toBe(true);
  return { words: rows, link: link.slice(PATTERN.length + 1) };
}

/** The row's Words tip and Link pattern value. */
async function row(): Promise<Printed> {
  const item = screen.getByRole("button", { name: "tracker" }).closest("li");
  const value = (term: string) =>
    [...(item?.querySelectorAll("dt") ?? [])].find((dt) => dt.textContent === term)?.nextElementSibling;
  const note = within(value("Words") as HTMLElement).getByRole("note");
  act(() => note.focus());
  const tip = (await screen.findByRole("tooltip")).textContent ?? "";
  act(() => note.blur());
  await waitFor(() => expect(screen.queryByRole("tooltip")).toBeNull());
  return { words: tip.split("; "), link: value("Link pattern")?.textContent ?? "" };
}

/** The Catalogue card's Capabilities lines and Link pattern check, read by opening the tab. */
async function card(user: ReturnType<typeof userEvent.setup>): Promise<Printed> {
  await user.click(screen.getByRole("tab", { name: "Catalogue" }));
  const region = await screen.findByRole("region", { name: "tracker" });
  const words = [...(within(region).getByText("Capabilities").nextElementSibling?.children ?? [])].map(
    (line) => line.textContent ?? "",
  );
  const link = within(region).getByText("Link pattern").nextElementSibling?.textContent ?? "";
  await user.click(screen.getByRole("tab", { name: "Sources" }));
  expect(link.startsWith(`${PATTERN} `)).toBe(true);
  return { words, link: link.slice(PATTERN.length + 1) };
}

beforeEach(() => {
  served = BEFORE;
  vi.mocked(post).mockImplementation(async (path, body) => serve(path, body as { fields?: string[] }));
  vi.useFakeTimers({ toFake: ["Date", "setInterval", "clearInterval"], now: Date.parse(LATER) + 60_000 });
  useStore.setState({ whoami: { authenticated: true, subject: "alice", org: "acme", roles: ["admin"] } });
  history.replaceState(null, "", "/documents?namespace=docs&sources=open");
});
afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.resetAllMocks();
  useStore.setState({ whoami: null });
  history.replaceState(null, "", "/");
  document.body.replaceChildren();
});

describe("a source's contract on the Library's three surfaces", () => {
  // Fails when the Contract section, the Sources row and the Catalogue card print a word
  // or the link pattern's check otherwise than one another, or when the report Qualify
  // waited for reaches the section alone, so the list and the card show the words before.
  it("print the same words and link pattern check, before Qualify and after its report", async () => {
    const user = userEvent.setup();
    const panel = document.createElement("div");
    document.body.append(panel);
    render(
      <SourcesList
        org="acme"
        namespace="docs"
        place={{ label: "acme/docs", noun: "namespace" }}
        manageable
        section="Sources"
        panel={panel}
      />,
    );
    await screen.findByRole("button", { name: "tracker" });
    const before: Printed = {
      words: [`Listing: proven ${listTimeTitle(AT)}`, "List changes: declared, not proven (cursor_gap)"],
      link: `Failed: ${FAILED}`,
    };
    expect(await row()).toEqual(before);
    expect(await card(user)).toEqual(before);

    await user.click(screen.getByRole("button", { name: "tracker" }));
    await screen.findByRole("region", { name: "Contract" });
    expect(section()).toEqual(before);

    await user.click(screen.getByRole("button", { name: "Qualify" }));
    expect(await screen.findByText("Checking this source against its spec…")).toBeInTheDocument();
    await act(async () => {
      await vi.advanceTimersByTimeAsync(10_000);
    });
    expect(await screen.findByText("Qualification finished: 2 proven, 0 not proven.")).toBeInTheDocument();
    const after: Printed = {
      words: [`Listing: proven ${listTimeTitle(LATER)}`, `List changes: proven ${listTimeTitle(LATER)}`],
      link: `Proven ${listTimeTitle(LATER)}`,
    };
    expect(section()).toEqual(after);
    // The finished wait reads the list again: the row and the card read the report.
    const lists = vi.mocked(post).mock.calls.filter(([path]) => path === "/v1/knowledge.source.list");
    expect(lists).toHaveLength(2);
    await user.keyboard("{Escape}");
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(await row()).toEqual(after);
    expect(await card(user)).toEqual(after);
  });
});
