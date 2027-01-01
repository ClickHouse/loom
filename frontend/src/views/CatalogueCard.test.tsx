// One catalogue card as the server answered it: its headline in words, a failed
// registration's state, its items (the first ten, Show all, a mirrored item by name), the
// summary line that names it, its contract's link pattern, its probe for an admin and a
// viewer, the withheld description and document count, the admin block's spend, rate and
// lint, which show only when the answer carries them, and what its mode advice's Apply
// sends for the card's source.
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { CatalogCard, CatalogItem, KnowledgeCatalogOutput, ModeMove } from "../api/catalog";
import fixture from "../api/catalog.fixture.json";
import { CLOCK_WORDS, MIRRORED_SPEND_NOTE, TIER_WORDS } from "../lib/catalogCard";
import { rateWords } from "../lib/knowledgeSources";
import { linkPatternLine } from "../lib/sourceContract";
import { badgeState } from "../test/badgeState";
import { act, cleanup, render, screen, within } from "../test/rtl";
import { CatalogueCard, DESCRIPTION_WITHHELD, DOCUMENTS_WITHHELD } from "./CatalogueCard";

const ADMIN: KnowledgeCatalogOutput = fixture.admin;
const VIEWER: KnowledgeCatalogOutput = fixture.viewer;
const [RUNBOOKS, PRIVATE] = ADMIN.sources;
const item = (n: number): CatalogItem => ({ ...RUNBOOKS.items[0], key: `channel:C${n}`, name: `channel-${n}` });
const probe = (...outcomes: string[]) => ({
  ran_at: "2026-12-01T09:30:00Z",
  failing: outcomes.includes("no_hit"),
  examples: outcomes.map((outcome, example) => ({ example, outcome, reason: "", card_rank: null })),
  hit_at_1: null,
});

function show(card: CatalogCard, summary: string[] = [], onEdit?: () => void) {
  render(<CatalogueCard card={card} summary={summary} org="acme" onApplied={() => {}} onEdit={onEdit} />);
  return screen.getByRole("region", { name: card.name });
}

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("CatalogueCard", () => {
  // Fails when kind and type are joined as a tag, the mode or state reads as a code, or
  // the tier and a clock show no words.
  it("shows the headline in words", () => {
    const card = show(RUNBOOKS);
    expect(within(card).getByText("source")).toBeInTheDocument();
    expect(card).not.toHaveTextContent("source:web");
    expect(within(card).getByText("rolling (28 days)")).toBeInTheDocument();
    expect(within(card).getByText("Recent copies")).toBeInTheDocument();
    expect(within(card).getByText("Authoritative")).toBeInTheDocument();
    // The state's badge follows the name.
    expect(card.textContent).toMatch(/^runbooksCurrent/);
    expect(card).toHaveTextContent("Content: Current · at");
    expect(card).toHaveTextContent("within 15m 0s");
    expect(card).toHaveTextContent("Discoverability: Does not apply");
  });

  // Fails when a live registration whose operation failed its scheduled probe three times
  // reads as a neutral code rather than a failure.
  it("shows a failed registration's state in words, in the danger tone", () => {
    const card = show({ ...RUNBOOKS, type: "registration", name: "orders", state: "failed" });
    expect(card.textContent).toMatch(/^ordersFailed/);
    expect(badgeState(card, "Failed")).toBe("danger");
  });

  // Fails when a card with no archive date, which every source card the server sends
  // carries as a current lifecycle, shows an archive row, or a set or reached date shows
  // none.
  it("shows an archive row only for an archive date", () => {
    expect(PRIVATE.lifecycle).toEqual({ status: "current", archived_on: null, preferred: [] });
    expect(show(PRIVATE)).not.toHaveTextContent(/Archived/);
    cleanup();
    expect(show(RUNBOOKS)).toHaveTextContent("Archived on2027-01-31. Use eng/handbook.");
    cleanup();
    const archived = { status: "archived" as const, archived_on: "2026-11-30", preferred: [] };
    expect(show({ ...RUNBOOKS, lifecycle: archived })).toHaveTextContent("ArchivedArchived on 2026-11-30.");
  });

  // Fails when the contract's link pattern reads otherwise than the Contract section and
  // the Library row print it, or a card whose contract declares none shows the row.
  it("shows the contract's link pattern with its fixture check", () => {
    const contract = RUNBOOKS.contract!;
    const linkRow = (card: CatalogCard) => within(show(card)).getByText("Link pattern").nextElementSibling;
    expect(linkRow(RUNBOOKS)).toHaveTextContent(
      `${contract.link_pattern!.pattern} ${linkPatternLine(contract.link_pattern!)}`,
    );
    cleanup();
    const failed = {
      pattern: "https://wiki.example.com/p/{id}",
      proven: false,
      proven_at: null,
      reason: "link_pattern:no_match (fixture e0/page-2.json)",
    };
    expect(linkRow({ ...RUNBOOKS, contract: { ...contract, link_pattern: failed } })).toHaveTextContent(
      `https://wiki.example.com/p/{id} Failed: ${failed.reason}`,
    );
    cleanup();
    expect(show({ ...RUNBOOKS, contract: { ...contract, link_pattern: null } })).not.toHaveTextContent("Link pattern");
  });

  // Fails when a tier's or a clock's word is shown without what it means.
  it("titles the tier and each clock state", async () => {
    const card = show(PRIVATE);
    const tier = within(card).getByText(TIER_WORDS.indexed_mirrored.word);
    act(() => tier.focus());
    expect(await screen.findByRole("tooltip")).toHaveTextContent(TIER_WORDS.indexed_mirrored.title);
    cleanup();
    const again = show(PRIVATE);
    const withheld = within(again).getByText(CLOCK_WORDS.withheld.word);
    act(() => withheld.focus());
    expect(await screen.findByRole("tooltip")).toHaveTextContent(CLOCK_WORDS.withheld.title);
  });

  // Fails when a card lists more than ten items before Show all, counts a summary line in
  // Show all, or Show all does not list them all.
  it("lists ten items, then all of them on Show all", async () => {
    const card = show({ ...RUNBOOKS, items: Array.from({ length: 500 }, (_, n) => item(n)) });
    expect(within(card).getAllByText(/^channel-\d+$/)).toHaveLength(10);
    await userEvent.click(within(card).getByRole("button", { name: "Show all 500 items" }));
    expect(within(card).getAllByText(/^channel-\d+$/)).toHaveLength(500);
    expect(within(card).queryByRole("button", { name: /^Show all/ })).toBeNull();
  });

  // Fails when a follow-mode card's summary line is counted as items, shows under another
  // card, or is lost.
  it("shows its own summary line under the card and nothing more", () => {
    const follow = { ...RUNBOOKS, name: "follow", items: [item(1), item(2), item(3)] };
    const summary = ["eng/follow: follows 500 channels", "eng/follow2: follows 3 channels"];
    const card = show(follow, summary);
    expect(within(card).getAllByText(/^channel-\d+$/)).toHaveLength(3);
    expect(within(card).queryByRole("button", { name: /^Show all/ })).toBeNull();
    expect(within(card).getByText("follows 500 channels")).toBeInTheDocument();
    expect(within(card).queryByText("follows 3 channels")).toBeNull();
  });

  // Fails when a mirrored item an admin's lists do not admit shows a count, or its listing
  // state is lost.
  it("shows a name-only item by its name and listing alone", () => {
    const card = show(PRIVATE);
    const row = within(card).getByText("p", { exact: true }).closest("li") as HTMLElement;
    expect(row).toHaveTextContent("stale");
    expect(row).not.toHaveTextContent(/document/);
    expect(card).toHaveTextContent("incident-review waits for its notice (3h 0m)");
  });

  // Fails when an admin does not read each failing example and missing field, a viewer
  // reads more than the counts, or a passing probe shows a line.
  it("words the probe for an admin and a viewer", () => {
    const failing = { probe: probe("ok", "no_hit", "ok"), missing_fields: ["label"] };
    const lines = within(show({ ...RUNBOOKS, ...failing })).getByRole("list", { name: "Probe" });
    expect(
      within(lines)
        .getAllByRole("listitem")
        .map((li) => li.textContent),
    ).toEqual(["Example 2 “Who owns the paging rota?”: found nothing", "field label is no longer provided"]);
    cleanup();
    expect(show({ ...VIEWER.sources[0], ...failing })).toHaveTextContent(
      "1 of 3 examples failed1 field no longer provided",
    );
    cleanup();
    expect(show({ ...RUNBOOKS, probe: probe("ok", "ok"), missing_fields: [] })).not.toHaveTextContent(/failed|found/);
  });

  // Fails when a failed expected property reads as a code, the Hit@1 line counts examples
  // the routing read did not rank, a viewer reads an example's question, or a card with
  // no examples shows a probe block.
  it("lists failing examples with their reason in words, and Hit@1", () => {
    const admin = show(RUNBOOKS, [], () => {});
    expect(within(admin).getByRole("list", { name: "Probe" })).toHaveTextContent(
      "Example 2 “Who owns the paging rota?”: found fewer than 2 hits",
    );
    expect(admin).toHaveTextContent("Hit@1 1 of 2");
    cleanup();
    const viewer = show(VIEWER.sources[0]);
    expect(within(viewer).getByRole("list", { name: "Probe" })).toHaveTextContent("1 of 3 examples failed");
    expect(viewer).not.toHaveTextContent(/paging rota/);
    expect(viewer).toHaveTextContent("Hit@1 1 of 2");
    expect(within(viewer).queryByRole("button", { name: /edit card/i })).not.toBeInTheDocument();
    cleanup();
    const none = show({ ...RUNBOOKS, examples: [], probe: null, missing_fields: [] });
    expect(within(none).queryByRole("list", { name: "Probe" })).not.toBeInTheDocument();
    expect(none).not.toHaveTextContent(/Hit@1/);
  });

  // Fails when a description withheld by a refusing finding is said so to a viewer, or not
  // to an admin, who has the findings.
  it("says a withheld description to an admin alone", () => {
    const refusing = { rule: "agent_phrase", action: "refuse", field: "description", detail: "agents must" };
    expect(show({ ...RUNBOOKS, description: null, card_lint: [refusing] })).toHaveTextContent(DESCRIPTION_WITHHELD);
    cleanup();
    expect(show({ ...VIEWER.sources[0], description: null })).not.toHaveTextContent(DESCRIPTION_WITHHELD);
  });

  // Fails when a card whose count is withheld from the caller shows a dash, as for copies
  // not counted yet, rather than saying it is withheld, or a counted card, or one whose
  // copies were not counted yet, says so.
  it("says a withheld document count is withheld", () => {
    expect(show({ ...RUNBOOKS, documents: null, counts_withheld: true })).toHaveTextContent(DOCUMENTS_WITHHELD);
    cleanup();
    expect(show(RUNBOOKS)).not.toHaveTextContent(DOCUMENTS_WITHHELD);
    cleanup();
    const row = within(show({ ...RUNBOOKS, documents: null })).getByText("Documents").nextElementSibling;
    expect(row).toHaveTextContent("—");
    expect(row).not.toHaveTextContent(DOCUMENTS_WITHHELD);
  });

  // Fails when the spend or rate shows without the answer carrying it, the rate reads in
  // other words than the Library row's, or the mirrored note is missing.
  it("shows the spend and rate the answer carries, and the mirrored note", () => {
    const card = show(RUNBOOKS);
    expect(card).toHaveTextContent("Last 30 days: $0.42 embedding, $0.10 extraction");
    expect(card).not.toHaveTextContent(MIRRORED_SPEND_NOTE);
    expect(card).toHaveTextContent(`Rate: ${rateWords(RUNBOOKS.rate).text}`);
    cleanup();
    expect(show(PRIVATE)).toHaveTextContent(MIRRORED_SPEND_NOTE);
    cleanup();
    const viewer = show(VIEWER.sources[0]);
    expect(viewer).not.toHaveTextContent(/Last 30 days|Rate:/);
    expect(within(viewer).queryByRole("list", { name: "Lint findings" })).toBeNull();
  });

  // Fails when a card's mode advice shows no line, Apply shows on a move the server does
  // not mark applicable (a viewer's) or not on one it does, or a card without advice (an
  // older server's, which sends no field) shows one.
  it("shows each move of its mode advice, and none without advice", () => {
    const admin = show(RUNBOOKS);
    expect(admin).toHaveTextContent("Move documents from rolling (28 days) to live:");
    expect(within(admin).getByRole("button", { name: "Apply" })).toBeInTheDocument();
    cleanup();
    const viewer = show(VIEWER.sources[0]);
    expect(viewer).toHaveTextContent("Move documents from rolling (28 days) to live:");
    expect(within(viewer).queryByRole("button", { name: "Apply" })).toBeNull();
    cleanup();
    expect(show({ ...RUNBOOKS, mode_advice: undefined })).not.toHaveTextContent(/^Move /m);
    cleanup();
    expect(show(PRIVATE)).not.toHaveTextContent("Move documents");
  });

  // Fails when a Drive source a worker syncs, which keeps no window and refuses every kind
  // option, is sent the window's days for a move to a rolling rung, or one Loom syncs,
  // whose mode is its window and which refuses a rung, is sent the rung.
  it("applies a move to a rolling rung as the window only on a Drive source Loom syncs", async () => {
    const fetchMock = vi.fn(async (_path: string, _init: { body: string }) => Response.json({ name: "drive" }));
    vi.stubGlobal("fetch", fetchMock);
    const move: ModeMove = {
      data_set: "documents",
      current: { name: "live", days: null, ttl_s: null },
      to: { name: "rolling", days: 28, ttl_s: null },
      reasons: ["reads_high", "latency_over_share"],
      signals: null,
      applicable: true,
    };
    const advice = { computed_at: "2026-12-01T09:30:00Z", window_days: 30, moves: [move] };
    const user = userEvent.setup();
    for (const engine of ["worker", "native"]) {
      const card = show({ ...RUNBOOKS, name: "drive", kind: "gdrive", engine, mode_advice: advice });
      await user.click(within(card).getByRole("button", { name: "Apply" }));
      await user.click(within(card).getByRole("button", { name: "Confirm" }));
      await vi.waitFor(() => expect(within(card).getByRole("heading", { name: "drive" })).toHaveFocus());
      cleanup();
    }
    const scope = { org: "acme", namespace: RUNBOOKS.namespace, name: "drive" };
    expect(fetchMock.mock.calls.map(([path]) => path)).toEqual(Array(2).fill("/v1/knowledge.source.update"));
    expect(fetchMock.mock.calls.map(([, init]) => JSON.parse(init.body))).toEqual([
      { ...scope, consumer: expect.any(String), modes: { documents: move.to } },
      { ...scope, consumer: expect.any(String), kind_options: { rolling_days: 28 } },
    ]);
  });

  // Fails when an admin's card with no spend (its ledger read failed), no rate (a
  // connected source) and no finding draws an empty admin block.
  it("draws no admin block with nothing to put in it", () => {
    expect(within(show(RUNBOOKS)).getByRole("group", { name: "Admin details" })).toBeInTheDocument();
    cleanup();
    const card = show({ ...RUNBOOKS, cost_30d: null, rate: null, card_lint: [] });
    expect(within(card).queryByRole("group", { name: "Admin details" })).toBeNull();
  });

  // Fails when a paused rate does not name its time as the Library row does.
  it("names a paused rate's time", () => {
    const paused = { state: "paused", paused_until: "2026-12-01T10:00:00Z", rate_limited_24h: 3 };
    const card = show({ ...RUNBOOKS, rate: { declared_rps: 2, learned_rps: null, rate_rps: null, ...paused } });
    const line = within(card).getByText(/^Rate:/);
    expect(line).toHaveTextContent(/^Rate: Paused until/);
    expect(line.querySelector("time")).toHaveAttribute("datetime", "2026-12-01T10:00:00.000Z");
  });

  // Fails when a lint row does not say whether its finding refused the card or advises.
  it("leads each lint finding with its action", () => {
    const refusing = { rule: "agent_phrase", action: "refuse", field: "description", detail: "agents must" };
    const card = show({ ...RUNBOOKS, card_lint: [refusing, ...(RUNBOOKS.card_lint ?? [])] });
    const rows = within(within(card).getByRole("list", { name: "Lint findings" })).getAllByRole("listitem");
    expect(rows.map((row) => row.textContent?.split(":")[0])).toEqual(["Refused", "Advice"]);
    expect(rows[1]).toHaveTextContent("description · where it stops missing_limits");
  });

  // Fails when Edit card… shows without `onEdit`, or does not call it.
  it("offers Edit card… only with onEdit", async () => {
    const onEdit = vi.fn();
    const card = show(RUNBOOKS, [], onEdit);
    await userEvent.click(within(card).getByRole("button", { name: "Edit card…" }));
    expect(onEdit).toHaveBeenCalledTimes(1);
    cleanup();
    expect(within(show(RUNBOOKS)).queryByRole("button", { name: "Edit card…" })).toBeNull();
  });
});
