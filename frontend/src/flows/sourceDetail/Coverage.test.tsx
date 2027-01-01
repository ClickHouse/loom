import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { KnowledgeSourceDetail, SourceCaller } from "../../lib/knowledgeSources";
import {
  ALL_READ,
  NOT_COUNTED_YET,
  PRIVATE_ONLY,
  UNREAD_FAILED,
  UNREAD_REASON_WORDS,
  type KnowledgeSourceUnread,
} from "../../lib/sourceUnread";
import { COVERED_LABEL, coveredWords, HIDDEN_REGISTRATION } from "../../lib/sourceCovering";
import { axeViolations } from "../../test/axe";
import { renderAsRoles, ROLE_NAMESPACE, type TestRole } from "../../test/renderAsRoles";
import { cleanup, render, screen, within } from "../../test/rtl";
import { SourceDetailsDialog } from "../SourceDetailsDialog";
import { CHECK_A_LINK, Coverage } from "./Coverage";

const READER: SourceCaller = { subject: "rae", admin: false, writer: false, orgAdmin: false, closed: false };
const ADMIN: SourceCaller = { ...READER, subject: "ada", admin: true, writer: true };

const DETAIL: KnowledgeSourceDetail = {
  name: "tickets",
  kind: "gdrive",
  credential_mode: "shared",
  access: "namespace",
  config: {},
  created_by: "ada",
  created_at: "",
  sync: {
    requested_at: "",
    last_synced_at: "2026-03-01T12:30:00+00:00",
    status: "ok",
    documents_seen: 4,
    changed: 4,
    removed: 0,
    unconverted: 0,
    unconverted_reasons: {},
    skipped: 0,
    error: "",
    links_written: 3,
    links_retracted: 1,
    links_invalid: 1,
    links_capped: 4,
    links_refused: { self_link: 1, relation_unknown: 2 },
  },
  documents: [],
};

const CHANNELS = {
  busy: null,
  expired: false,
  headingId: "channels",
  rowRef: () => {},
  onReadAgain: () => {},
  onRemove: () => {},
};

function show(detail: KnowledgeSourceDetail, caller: SourceCaller, hidden = false) {
  return render(
    <Coverage
      org="acme"
      namespace="docs"
      detail={detail}
      caller={caller}
      hidden={hidden}
      channels={CHANNELS}
      onWaitingChanged={() => {}}
    />,
  );
}

const linksBlock = () => screen.queryByRole("heading", { name: /^Links, last pass/ })?.closest("section") ?? null;

describe("Coverage: links of the last pass", () => {
  // Fails when an administrator cannot read what the last pass did to the links, or a
  // refusal reason is only reachable on hover.
  it("an administrator sees the counts and one line per refusal reason", async () => {
    const { container } = show(DETAIL, ADMIN);
    const block = linksBlock();
    expect(block).not.toBeNull();
    const section = within(block as HTMLElement);
    expect(section.getByRole("heading", { name: /^Links, last pass \(.+\)$/ })).toBeInTheDocument();
    const terms = section.getAllByRole("term").map((t) => t.textContent);
    const values = section.getAllByRole("definition").map((d) => d.textContent);
    expect(Object.fromEntries(terms.map((t, i) => [t, values[i]]))).toEqual({
      Written: "3",
      Retracted: "1",
      Invalid: "1",
      Capped: "4",
      Refused: "3",
    });
    const reasons = section.getByRole("list", { name: "Links refused, by reason" });
    expect(
      within(reasons)
        .getAllByRole("listitem")
        .map((li) => li.textContent),
    ).toEqual(["relation_unknown 2", "self_link 1"]);
    expect(await axeViolations(container)).toEqual([]);
  });

  // Fails when a reader of the place is shown counts the dashboard keeps for its
  // administrators.
  it("a reader sees the progress line and no links block", () => {
    show(DETAIL, READER);
    expect(screen.getByText("Progress")).toBeInTheDocument();
    expect(linksBlock()).toBeNull();
  });

  // Fails when an answer without the counts (an older server's) renders an empty block,
  // or a source whose details are withheld shows one.
  it("an answer without the counts, or a withheld source, shows no block", () => {
    const older = { ...DETAIL.sync };
    for (const name of ["links_written", "links_retracted", "links_invalid", "links_capped", "links_refused"] as const)
      delete older[name];
    const first = show({ ...DETAIL, sync: older }, ADMIN);
    expect(linksBlock()).toBeNull();
    first.unmount();
    show(DETAIL, ADMIN, true);
    expect(linksBlock()).toBeNull();
  });

  // Fails when a source the server shows no counts of reads its default zeros as a pass
  // that wrote nothing: a mirrored, a worker or a connected source's sync carries them.
  it.each([
    ["mirrored", { access: "mirrored" }],
    ["worker", { kind: "mcp" }],
    ["connected", { credential_mode: "connected" }],
  ])("a %s source shows no block", (_name, over) => {
    const zeros = {
      ...DETAIL.sync,
      links_written: 0,
      links_retracted: 0,
      links_invalid: 0,
      links_capped: 0,
      links_refused: {},
    };
    show({ ...DETAIL, ...over, sync: zeros }, ADMIN);
    expect(screen.getByText("Progress")).toBeInTheDocument();
    expect(linksBlock()).toBeNull();
  });

  // Fails when an administrator cannot read which items' machine blocks the last pass
  // ignored and why, or a reader of the place is shown them.
  it("an administrator sees each ignored machine block and a reader none", async () => {
    const issues = [
      { address: "https://tracker.example.com/acme/41", block: "verdict", reason: "block_untrusted" },
      { address: "https://tracker.example.com/acme/42", block: "verdict", reason: "block_malformed" },
    ];
    const withIssues = { ...DETAIL, sync: { ...DETAIL.sync, block_issues: issues } };
    const { container } = show(withIssues, ADMIN);
    const list = within(linksBlock() as HTMLElement).getByRole("list", { name: "Machine blocks ignored" });
    expect(
      within(list)
        .getAllByRole("listitem")
        .map((li) => li.textContent),
    ).toEqual([
      "verdict block untrusted in https://tracker.example.com/acme/41",
      "verdict block malformed in https://tracker.example.com/acme/42",
    ]);
    expect(await axeViolations(container)).toEqual([]);
    cleanup();
    show(withIssues, READER);
    expect(screen.queryByRole("list", { name: "Machine blocks ignored" })).toBeNull();
  });

  // Fails when a pass that refused nothing lists an empty reasons list.
  it("a pass with no refusal lists no reasons", () => {
    show({ ...DETAIL, sync: { ...DETAIL.sync, links_refused: {} } }, ADMIN);
    expect(within(linksBlock() as HTMLElement).queryByRole("list")).toBeNull();
  });
});

describe("Coverage: the backfill of a profile change", () => {
  const derivation = {
    profile_version: 3,
    state: "backfill",
    done: 1200,
    total: 5000,
    unprocessed: { too_large: 2, busy: 1 },
  };

  // Fails when the backfill's progress or the items it gave up on are only reachable on
  // hover, or a reason is not a line of its own.
  it("shows the backfill line and one visible line per reason given up", async () => {
    const { container } = show({ ...DETAIL, derivation }, ADMIN);
    expect(screen.getByText("Backfill to profile version 3: 1,200 / 5,000 items examined")).toBeVisible();
    const reasons = screen.getByRole("list", { name: "Items not re-derived, by reason" });
    expect(
      within(reasons)
        .getAllByRole("listitem")
        .map((li) => li.textContent),
    ).toEqual(["busy 1", "too_large 2"]);
    expect(await axeViolations(container)).toEqual([]);
  });

  // Fails when a reader the server shows no counts is told nothing of a running backfill,
  // or a cancelled one does not say what goes on.
  it("words a backfill without counts and a cancelled one", () => {
    show({ ...DETAIL, derivation: { profile_version: 3, state: "catch_up", done: 0, total: 0 } }, READER);
    expect(screen.getByText("Catch-up to profile version 3 under way")).toBeInTheDocument();
    cleanup();
    show({ ...DETAIL, derivation: { ...derivation, state: "cancelled", unprocessed: {} } }, ADMIN);
    expect(
      screen.getByText("Cancelled at 1,200 / 5,000: the backfill stops; items the sync reads again still re-derive"),
    ).toBeInTheDocument();
  });

  // Fails when a current source, or an older server's answer, shows a backfill line.
  it("a current source and an answer without the field show no line", () => {
    show({ ...DETAIL, derivation: { profile_version: 3, state: "current", done: 5000, total: 5000 } }, ADMIN);
    expect(screen.queryByText(/profile version/)).toBeNull();
    expect(screen.queryByRole("list", { name: "Items not re-derived, by reason" })).toBeNull();
    cleanup();
    show(DETAIL, ADMIN);
    expect(screen.queryByText(/profile version/)).toBeNull();
  });
});

const blocksBlock = () =>
  screen.queryByRole("heading", { name: /^Blocks left out, last pass/ })?.closest("section") ?? null;

describe("Coverage: blocks the last pass left out", () => {
  const PAGES: KnowledgeSourceDetail = {
    ...DETAIL,
    kind: "notion",
    sync: { ...DETAIL.sync, skipped_blocks: { pdf: 2, child_database: 1, audio: 0 } },
  };

  // Fails when an administrator cannot read which blocks the last pass left out of a page
  // store's copies, or a type it left none of is listed.
  it("an administrator sees one line per block type in name order", async () => {
    const { container } = show(PAGES, ADMIN);
    const section = within(blocksBlock() as HTMLElement);
    expect(section.getByRole("heading", { name: /^Blocks left out, last pass \(.+\)$/ })).toBeInTheDocument();
    const types = section.getByRole("list", { name: "Blocks left out, by type" });
    expect(
      within(types)
        .getAllByRole("listitem")
        .map((li) => li.textContent),
    ).toEqual(["child_database 1", "pdf 2"]);
    expect(await axeViolations(container)).toEqual([]);
  });

  // Fails when a reader of the place, a withheld source, a pass that left nothing out or an
  // answer without the counts shows a block.
  it("a reader, a withheld source, an empty count and an older answer show no block", () => {
    const shown = [
      show(PAGES, READER),
      show(PAGES, ADMIN, true),
      show({ ...PAGES, sync: { ...PAGES.sync, skipped_blocks: {} } }, ADMIN),
      show(DETAIL, ADMIN),
    ];
    expect(blocksBlock()).toBeNull();
    for (const s of shown) s.unmount();
  });
});

const partsBlock = () =>
  screen.queryByRole("heading", { name: /^Parts left out, last pass/ })?.closest("section") ?? null;

describe("Coverage: parts the last pass left out", () => {
  const PER_ITEM: KnowledgeSourceDetail = {
    ...DETAIL,
    access: "mirrored",
    sync: { ...DETAIL.sync, parts_left_out: 3 },
  };

  // Fails when an administrator cannot read how many embedded parts, such as comments a
  // viewer may not open, the last pass left out of a per-item source's copies.
  it("an administrator sees how many parts the last pass left out", async () => {
    const { container } = show(PER_ITEM, ADMIN);
    const section = within(partsBlock() as HTMLElement);
    expect(section.getByRole("heading", { name: /^Parts left out, last pass \(.+\)$/ })).toBeInTheDocument();
    expect(section.getByText(/^3 parts with their own access/)).toBeInTheDocument();
    expect(await axeViolations(container)).toEqual([]);
  });

  // Fails when a reader of the place, a withheld source, a pass that left nothing out or an
  // answer without the count shows the block.
  it("a reader, a withheld source, a zero count and an older answer show no block", () => {
    const shown = [
      show(PER_ITEM, READER),
      show(PER_ITEM, ADMIN, true),
      show({ ...PER_ITEM, sync: { ...PER_ITEM.sync, parts_left_out: 0 } }, ADMIN),
      show(DETAIL, ADMIN),
    ];
    expect(partsBlock()).toBeNull();
    for (const s of shown) s.unmount();
  });
});

const boardsBlock = () => screen.queryByRole("heading", { name: /^Boards/ })?.closest("section") ?? null;

describe("Coverage: a github source's boards", () => {
  const BOARDS: KnowledgeSourceDetail = {
    ...DETAIL,
    kind: "github",
    boards: [
      {
        board: "acme/7",
        title: "Roadmap",
        status: "ok",
        error: "",
        listed_at: "2026-03-01T12:00:00Z",
        fields: { F1: "Priority" },
        counts: { member: 12, withheld: 3, not_indexed: 1, drafts: 2, pending: 0 },
        withheld_by_repository: { "beta/tools": 2 },
      },
      {
        board: "acme/9",
        title: "",
        status: "pending",
        error: "",
        listed_at: "",
        fields: {},
        counts: {},
        withheld_by_repository: {},
      },
    ],
  };

  it("shows each board's status and its items by state, with the repositories outside the installation", async () => {
    const { container } = show(BOARDS, READER);
    const block = boardsBlock();
    expect(block).not.toBeNull();
    const rows = within(block as HTMLElement).getAllByRole("listitem");
    expect(rows.map((li) => li.textContent)).toEqual([
      "Roadmap (acme/7): Read; 12 members, 3 withheld, 1 not indexed, 2 draftsWithheld, outside the installation: beta/tools (2)",
      "acme/9: Not read yet",
    ]);
    expect(await axeViolations(container)).toEqual([]);
  });

  it("a withheld source and a source with no boards show none", () => {
    const shown = [show(BOARDS, ADMIN, true), show(DETAIL, ADMIN)];
    expect(boardsBlock()).toBeNull();
    for (const s of shown) s.unmount();
  });
});

const UNREAD: KnowledgeSourceUnread = {
  listing_id: "p1",
  at: "2026-01-02T03:04:05+00:00",
  counts: { excluded: 3, too_large: 1 },
  uncounted: ["acl_stale"],
  truncated: false,
  items: [
    {
      reason: "excluded",
      rule_id: "person",
      entry_id: "sx_0123456789ab",
      created_at: "2026-01-01T00:00:00+00:00",
      count: 2,
    },
    {
      reason: "excluded",
      rule_id: "r_1",
      address: "https://docs.example.com/d/1",
      seen_at: "2026-01-02T03:04:05+00:00",
    },
  ],
};

const heading = () => screen.queryByRole("heading", { name: /Not read/ });

describe("Coverage, Not read", () => {
  afterEach(cleanup);

  it("shows an admin each reason in words with its id, unknown counts and a keep-out line with no address", async () => {
    const { container } = show({ ...DETAIL, unread: UNREAD }, ADMIN);
    const section = heading()!.closest("section")!;
    expect(section).toHaveTextContent("excluded by a rule3 excluded");
    expect(section).toHaveTextContent("too large1 too_large");
    expect(section).toHaveTextContent("stale accessunknown acl_stale");
    expect(section).toHaveTextContent("Kept out by a person erasure: entry sx_0123456789ab, 2026-01-01, 2 documents");
    expect(section).toHaveTextContent("https://docs.example.com/d/1");
    expect(await axeViolations(container)).toEqual([]);
  });

  it("words a keep-out line whose date could not be read", () => {
    const items = [{ reason: "excluded", rule_id: "person", entry_id: "sx_1", created_at: "", count: 1 }];
    show({ ...DETAIL, unread: { ...UNREAD, items } }, ADMIN);
    expect(heading()!.closest("section")).toHaveTextContent("entry sx_1, date unknown, 1 document");
  });

  it("says a listing was not counted yet, and why when the read failed", () => {
    show({ ...DETAIL, unread: null }, ADMIN);
    const section = heading()!.closest("section")!;
    expect(section).toHaveTextContent(NOT_COUNTED_YET);
    expect(section).not.toHaveTextContent(UNREAD_FAILED);
    cleanup();
    show({ ...DETAIL, unread: null, degraded: ["knowledge.source.inspect: unread_failed (RuntimeError)"] }, ADMIN);
    expect(heading()!.closest("section")).toHaveTextContent(UNREAD_FAILED);
  });

  // Fails when a listing whose counts the server withheld, which names every reason
  // uncounted, reads as every item read.
  it("shows a listing whose counts are withheld as unknown, never all read", () => {
    const uncounted = Object.keys(UNREAD_REASON_WORDS);
    show({ ...DETAIL, unread: { listing_id: "p1", at: UNREAD.at, counts: {}, uncounted } }, ADMIN);
    const section = heading()!.closest("section")!;
    expect(section).not.toHaveTextContent(ALL_READ);
    expect(section).toHaveTextContent("too largeunknown too_large");
    expect(section).toHaveTextContent("stale accessunknown acl_stale");
  });

  it("says every item was read when nothing is counted", () => {
    show({ ...DETAIL, unread: { ...UNREAD, counts: {}, uncounted: [], items: [] } }, ADMIN);
    expect(heading()!.closest("section")).toHaveTextContent(ALL_READ);
  });

  it("tells an admin below platform admin that a private source's record is for platform admins, never all read", () => {
    show({ ...DETAIL, access: "mirrored", unread: { listing_id: "", at: "", counts: {}, private_only: true } }, ADMIN);
    const section = heading()!.closest("section")!;
    expect(section).toHaveTextContent(PRIVATE_ONLY);
    expect(section).not.toHaveTextContent(ALL_READ);
  });

  it("draws no section for an answer without the field, nor for a reader", () => {
    show(DETAIL, ADMIN);
    expect(heading()).toBeNull();
    cleanup();
    show({ ...DETAIL, unread: UNREAD }, READER);
    expect(heading()).toBeNull();
  });
});

describe("Coverage, Not read, in a source's details", () => {
  const INSPECT = "/v1/knowledge.source.inspect";
  // The inspect answer, or when null a failure carrying a request id; any other path is an
  // op the server does not know.
  let inspected: KnowledgeSourceDetail | null = null;
  const fetchMock = vi.fn(async (path: string, _init?: RequestInit) => {
    const json = (body: unknown, status: number, headers: Record<string, string> = {}) =>
      new Response(JSON.stringify(body), { status, headers });
    if (path !== INSPECT) return json({ detail: { code: "UNKNOWN_OP", message: "no such operation" } }, 404);
    if (inspected) return json(inspected, 200);
    return json({ detail: { code: "INTERNAL_ERROR", message: "internal error" } }, 500, { "X-Request-Id": "rq-7f3a" });
  });
  const details = (caller: SourceCaller) => () => (
    <SourceDetailsDialog
      org="dev"
      namespace={ROLE_NAMESPACE}
      name={DETAIL.name}
      noun="namespace"
      caller={caller}
      onChanged={() => {}}
      onClose={() => {}}
    />
  );

  beforeEach(() => {
    fetchMock.mockClear();
    vi.stubGlobal("fetch", fetchMock);
  });
  afterEach(() => vi.unstubAllGlobals());

  // Fails when the Not read section makes a request of its own, or is drawn for a viewer:
  // an admin's details read the same with an unread record as without one, and each
  // reader's the one inspect answer.
  it("draws from the one inspect answer, adds no request and is an admin's alone", async () => {
    const cases: [string, TestRole, SourceCaller, KnowledgeSourceDetail][] = [
      ["viewer", "viewer", READER, { ...DETAIL, unread: UNREAD }],
      ["admin, no record", "admin", ADMIN, DETAIL],
      ["admin", "admin", ADMIN, { ...DETAIL, unread: UNREAD }],
    ];
    const made: Record<string, string[]> = {};
    for (const [key, role, caller, answer] of cases) {
      inspected = answer;
      fetchMock.mockClear();
      await renderAsRoles(details(caller), [role], async (_role, view) => {
        await view.findByRole("heading", { name: "Coverage" });
        expect(view.queryByRole("heading", { name: /Not read/ }) !== null, key).toBe(key === "admin");
        made[key] = fetchMock.mock.calls.map(([path]) => path).sort();
      });
    }
    expect(made.admin).toEqual(made["admin, no record"]);
    for (const key of ["viewer", "admin"])
      expect(
        made[key].filter((path) => path === INSPECT),
        key,
      ).toEqual([INSPECT]);
  });

  // Fails when a failed inspect loses its request id, or draws a Not read section.
  it("shows a failed inspect's request id and no Not read section", async () => {
    inspected = null;
    await renderAsRoles(details(ADMIN), ["admin"], async (_role, view) => {
      expect(await view.findByRole("alert")).toHaveTextContent("Request id rq-7f3a");
      expect(view.queryByRole("heading", { name: /Not read/ })).toBeNull();
    });
  });
});

describe("Coverage, Check a link", () => {
  afterEach(cleanup);
  const button = () => screen.queryByRole("button", { name: CHECK_A_LINK });

  // Fails when a reader, or an admin whose source details are withheld, is offered it.
  it("offers Check a link to the place's administrator alone", () => {
    show(DETAIL, ADMIN);
    expect(button()).not.toBeNull();
    cleanup();
    show(DETAIL, READER);
    expect(button()).toBeNull();
    cleanup();
    show(DETAIL, ADMIN, true);
    expect(button()).toBeNull();
  });

  it("opens the dialog over the details", async () => {
    show(DETAIL, ADMIN);
    await userEvent.setup().click(button()!);
    expect(await screen.findByRole("dialog", { name: "Check a link" })).toBeInTheDocument();
  });
});

describe("Coverage: covered items and other registrations", () => {
  // Fails when a connected source's owner is not told how many items a shared source
  // already gives them, or when an overlap names a place the server left unnamed.
  it("shows the covered count and each overlap, a hidden registration unnamed", async () => {
    const detail: KnowledgeSourceDetail = {
      ...DETAIL,
      credential_mode: "connected",
      covered: 12,
      duplicate_reason: "support reads it apart",
      overlaps: [
        { namespace: "eng", name: "wiki", items: 9 },
        { namespace: "", name: "", items: 1 },
      ],
    };
    const { container } = show(detail, READER);
    expect(screen.getByText(coveredWords(12))).toBeInTheDocument();
    const list = screen.getByRole("list", { name: "Items in common with other registrations" });
    expect(
      within(list)
        .getAllByRole("listitem")
        .map((li) => li.textContent),
    ).toEqual(["eng/wiki: 9 items in common", `${HIDDEN_REGISTRATION}: 1 item in common`]);
    expect(screen.getByText("Kept for: support reads it apart")).toBeInTheDocument();
    expect(await axeViolations(container)).toEqual([]);
  });

  it("shows neither to a caller the details are hidden from, nor before a pass counted them", () => {
    show({ ...DETAIL, overlaps: [{ namespace: "eng", name: "wiki", items: 9 }] }, READER, true);
    expect(screen.queryByRole("heading", { name: /Also registered/ })).toBeNull();
    cleanup();
    show(DETAIL, READER);
    expect(screen.queryByRole("heading", { name: /Also registered/ })).toBeNull();
    expect(screen.queryByText(COVERED_LABEL)).toBeNull();
  });

  // Fails when a connected source that left nothing to a shared source still shows a
  // Covered row, as one of an org with no shared source would on every card.
  it("shows no Covered row for a count of 0", () => {
    show({ ...DETAIL, credential_mode: "connected", covered: 0 }, READER);
    expect(screen.queryByText(COVERED_LABEL)).toBeNull();
  });
});
