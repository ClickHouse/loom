// The `knowledge.catalog` client over a fake `fetch`. The fixture's pages, written from the
// server models by tests/unit/test_catalog_wire_fixture.py, are typed as this module's
// answer, so a field renamed, retyped or dropped on either side fails the build's type
// check; and each read sends the body its view needs and follows `next.cursor`.
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  CardUnreadError,
  CARD_FIELDS,
  CATALOG_MAX_PAGES,
  readCatalog,
  readRepositorySetCard,
  readSourceCard,
  readSourceItems,
  type CatalogCard,
  type KnowledgeCatalogOutput,
} from "./catalog";
import fixture from "./catalog.fixture.json";

const ADMIN: KnowledgeCatalogOutput = fixture.admin;
const VIEWER: KnowledgeCatalogOutput = fixture.viewer;
const LIVE: CatalogCard = fixture.live;
const COMPOSITE: CatalogCard = fixture.composite;
const SCOPE = { org: "acme", namespace: "eng" };

let answer: (body: Record<string, unknown>) => KnowledgeCatalogOutput;
const fetchMock = vi.fn(async (path: string, init: { body: string }) => {
  if (path !== "/v1/knowledge.catalog") throw new Error(`unexpected call: ${path}`);
  return Response.json(answer(JSON.parse(init.body) as Record<string, unknown>));
});
const sent = () =>
  fetchMock.mock.calls.map(([, init]) => {
    const { consumer: _label, ...body } = JSON.parse(init.body) as Record<string, unknown>;
    return body;
  });

beforeEach(() => vi.stubGlobal("fetch", fetchMock));
afterEach(() => {
  vi.clearAllMocks();
  vi.unstubAllGlobals();
});

describe("the fixture's pages", () => {
  // Fails when the server-written pages stop carrying what the dashboard reads of them.
  it("carry every part the cards read", () => {
    const [runbooks, admin] = [VIEWER.sources[0], ADMIN.sources[0]];
    expect(runbooks.mode?.computed).toEqual({ name: "rolling", days: 28, ttl_s: null });
    expect(runbooks.probe?.failing).toBe(true);
    expect(runbooks.items[0].content_state).toBe("current");
    expect([runbooks.cost_30d, runbooks.rate, runbooks.card_lint]).toEqual([null, null, null]);
    expect(admin.cost_30d?.window_days).toBe(30);
    expect(admin.rate?.state).toBe("throttled");
    expect(admin.card_lint?.[0].rule).toBe("missing_limits");
  });

  // Fails when a live source's card stops carrying its operations' calls and schema cards.
  it("carry a live source's operations", () => {
    const [op] = LIVE.live?.operations ?? [];
    expect(op?.example.op).toBe("live.query");
    expect(op?.params.map((p) => p.name)).toEqual(["start", "level"]);
    expect(LIVE.live?.schema_cards).toEqual(["live-card:events:db.errors"]);
  });

  // Fails when a composite read's card stops carrying its parts in order and its call.
  it("carry a composite read's parts and call", () => {
    expect(COMPOSITE.type).toBe("composite");
    expect(COMPOSITE.composite?.parts.map((p) => p.id)).toEqual(["blockers", "branches", "fixes", "lines"]);
    expect(COMPOSITE.composite?.example.op).toBe("eng/composite/blocker_fixes");
  });
});

describe("readCatalog", () => {
  // Fails when a read names fewer parts than a card shows (the card would be partial, or
  // carry no contract), asks for the progress no card shows, drops `lint`, or does not
  // follow the cursor.
  it("reads every page with the parts a card shows and its contract", async () => {
    answer = (body) => (body.cursor ? VIEWER : { ...VIEWER, next: { arguments: { cursor: "c2" } } });
    const read = await readCatalog(SCOPE, { lint: false });
    expect(read.pages).toHaveLength(2);
    expect(read.cut).toBe(false);
    const fields = [...CARD_FIELDS];
    expect(fields).toContain("contract");
    expect(fields).not.toContain("progress");
    expect(sent()).toEqual([
      { org: "acme", namespace: "eng", fields, lint: false },
      { org: "acme", namespace: "eng", fields, lint: false, cursor: "c2" },
    ]);
  });

  // Fails when a read follows more than CATALOG_MAX_PAGES pages, or does not say it stopped.
  it("stops at CATALOG_MAX_PAGES and says the catalogue was cut", async () => {
    answer = () => ({ ...ADMIN, next: { arguments: { cursor: "more" } } });
    const read = await readCatalog(SCOPE, { lint: true });
    expect(read.pages).toHaveLength(CATALOG_MAX_PAGES);
    expect(read.cut).toBe(true);
  });
});

describe("one source's reads", () => {
  // Fails when the dialog's item read leaves out `include_items` or `fields`, or takes the
  // items of another card the answer carries.
  it("reads one source's items in server order", async () => {
    const other: CatalogCard = { ...ADMIN.sources[1], items: [{ ...ADMIN.sources[0].items[0], key: "channel:X" }] };
    answer = (body) =>
      body.cursor
        ? {
            ...ADMIN,
            sources: [
              { ...ADMIN.sources[0], continued: true, items: [{ ...ADMIN.sources[0].items[0], key: "folder:b" }] },
            ],
          }
        : { ...ADMIN, sources: [ADMIN.sources[0], other], next: { arguments: { cursor: "c2" } } };
    const read = await readSourceItems(SCOPE, "runbooks");
    expect(read.items.map((i) => i.key)).toEqual(["folder:ops", "folder:b"]);
    expect(sent()[0]).toEqual({
      org: "acme",
      namespace: "eng",
      sources: ["runbooks"],
      fields: ["items"],
      include_items: true,
    });
  });

  // Fails when a one-source read asks for more than the fields its view shows, or lists
  // items.
  it("reads one source's card with only the fields asked for", async () => {
    answer = () => ADMIN;
    expect((await readSourceCard(SCOPE, "private-chat", ["clocks", "mode"]))?.name).toBe("private-chat");
    expect(sent()).toEqual([
      { org: "acme", namespace: "eng", sources: ["private-chat"], fields: ["clocks", "mode"], include_items: false },
    ]);
    expect(await readSourceCard(SCOPE, "gone", ["mode_advice"])).toBeNull();
  });
});

describe("readRepositorySetCard", () => {
  const unread = (reason: string): KnowledgeCatalogOutput => ({
    ...ADMIN,
    repository_sets: [{ ...ADMIN.repository_sets[0], description: null, tags: [] }],
    coverage: { legs: [{ leg: "catalog", state: "partial", reason, namespaces: ["eng"] }] },
  });

  // Fails when the form's read lists sources, or a set the catalogue does not list is not
  // null.
  it("reads the set's card, null for a set not listed", async () => {
    answer = () => ADMIN;
    expect((await readRepositorySetCard(SCOPE, "repo:acme-docs"))?.description).toBe(
      "The design notes of the acme repository.",
    );
    expect(sent()).toEqual([
      { org: "acme", namespace: "eng", kinds: ["repository"], fields: ["items"], include_items: false },
    ]);
    expect(await readRepositorySetCard(SCOPE, "repo:gone")).toBeNull();
  });

  // Fails when a read that left the cards or the sets unread hands the form a blank card,
  // or none, as the stored one (a save of the tags would replace the stored tags), or a
  // set not counted yet reads as a failure.
  it("throws when the read left the sets or their cards unread", async () => {
    for (const reason of ["cards_unread", "sets_unread"]) {
      answer = () => unread(reason);
      await expect(readRepositorySetCard(SCOPE, "repo:acme-docs"), reason).rejects.toThrow(CardUnreadError);
    }
    // Sets not counted yet: the set is not listed yet, which is no failed read.
    answer = () => ({ ...unread("sets_pending"), repository_sets: [] });
    expect(await readRepositorySetCard(SCOPE, "repo:acme-docs")).toBeNull();
  });
});
