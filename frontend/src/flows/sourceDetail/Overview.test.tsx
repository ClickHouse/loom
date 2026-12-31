// A source's Overview opens on its card for every reader of the place: the description,
// tags, authority grade and archive from the details' card, and the four clocks and the
// tier from one catalogue read of the source, the details' only clocks. The read asks for
// the clocks and the mode alone, and is made again with each read of the details; a server
// without the card or the catalogue shows none of their lines, and a failed read says so
// with its request id. Edit card… is the place's administrator's, over a card that was read.
// Right after Last sync, the place's administrator's details say when a change notification
// last asked for a sync, and the share of written documents the notifications' syncs wrote.
// The server answers both to namespace administrators alone, so a viewer's details, and an
// older server's, carry neither and show no Last hint.
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { KnowledgeCatalogOutput } from "../../api/catalog";
import fixture from "../../api/catalog.fixture.json";
import type { KnowledgeSourceDetail, KnowledgeSourceSync } from "../../lib/knowledgeSources";
import { axeViolations } from "../../test/axe";
import { useStore } from "../../lib/state";
import { renderAsRoles, ROLE_NAMESPACE } from "../../test/renderAsRoles";
import { cleanup, render, screen } from "../../test/rtl";
import { CARD_NOT_READ, CLOCKS_UNREAD } from "./CardBlock";
import { Overview } from "./Overview";
import { detailView } from "./view";

const ADMIN_PAGE: KnowledgeCatalogOutput = fixture.admin;
const CARD = {
  description: "Holds the team's runbooks since 2024; dates are edit dates.",
  tags: ["team:platform"],
  authority: "authoritative",
  lifecycle: { status: "archived", archived_on: "2026-01-31", preferred: ["team/handbook"] },
};
const DETAIL: KnowledgeSourceDetail = {
  name: "runbooks",
  kind: "gdrive",
  credential_mode: "shared",
  access: "namespace",
  config: { folder_ids: ["abc"] },
  created_by: "alice",
  created_at: "",
  sync: {
    requested_at: "",
    last_synced_at: "",
    status: "ok",
    documents_seen: 0,
    changed: 0,
    removed: 0,
    unconverted: 0,
    unconverted_reasons: {},
    skipped: 0,
    error: "",
  },
  documents: [],
  card: CARD,
};
// The source's card as the catalogue answers it: every clock, the tier `rolling`.
const CLOCKS = {
  ...ADMIN_PAGE.sources[0],
  clocks: {
    content: { at: "2026-12-01T09:30:00Z", bound_s: 900, state: "current" },
    permissions: { at: null, bound_s: 3600, state: "behind" },
    discoverability: { at: null, bound_s: 0, state: "not_applicable" },
    deletion: { at: "2026-12-01T09:30:00Z", bound_s: 259200, state: "withheld" },
  },
};

let answer: () => Response;
const fetchMock = vi.fn(async (path: string, _init: { body: string }) => {
  if (path !== "/v1/knowledge.catalog") throw new Error(`unexpected call: ${path}`);
  return answer();
});
const sent = () =>
  fetchMock.mock.calls.map(([, init]) => {
    const { consumer: _label, ...body } = JSON.parse(init.body) as Record<string, unknown>;
    return body;
  });

function overview(detail: KnowledgeSourceDetail = DETAIL, onEditCard?: () => void, version = 0) {
  return (
    <main>
      <Overview
        org="acme"
        namespace={ROLE_NAMESPACE}
        detail={detail}
        view={detailView(detail, "namespace")}
        version={version}
        onEditCard={onEditCard}
      />
    </main>
  );
}

beforeEach(() => {
  vi.stubGlobal("fetch", fetchMock);
  answer = () => Response.json({ ...ADMIN_PAGE, sources: [CLOCKS] });
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
  vi.unstubAllGlobals();
});

describe("the Overview's card", () => {
  // Fails when a reader misses a part of the card, a clock shows without its state, time or
  // bound, the clocks show twice, Edit card… shows to anyone but the place's administrator,
  // or the read asks for more than the clocks and the mode.
  it("shows every reader the card, its clocks and tier, and an admin Edit card…", async () => {
    await renderAsRoles(
      // The details hand Edit card… to the place's administrator (`caller.admin`).
      () => overview(DETAIL, useStore.getState().myNamespaces?.[0]?.role === "admin" ? vi.fn() : undefined),
      ["viewer", "admin"],
      async (role, view) => {
        const edit = view.queryByRole("button", { name: "Edit card…" });
        expect(!!edit, role).toBe(role === "admin");
        expect(await view.findByText(/^Content:/, {}, { timeout: 5000 }), role).toBeInTheDocument();
        expect(view.getByText(CARD.description)).toBeInTheDocument();
        expect(view.getByText("team:platform")).toBeInTheDocument();
        expect(view.getByText("Authoritative")).toBeInTheDocument();
        expect(view.getByText("Recent copies")).toBeInTheDocument();
        expect(view.getByText("2026-01-31. Use team/handbook.")).toBeInTheDocument();
        const content = view.getByText(/^Content:/);
        expect(content).toHaveTextContent(/^Content: Current · at .+ · within 15m 0s$/);
        expect(view.getAllByText(/^Content:/)).toHaveLength(1);
        expect(view.getByText(/^Permissions:/)).toHaveTextContent("Permissions: Behind · at — · within 60m 0s");
        expect(view.getByText(/^Discoverability:/)).toHaveTextContent(/^Discoverability: Does not apply$/);
        expect(view.getByText(/^Deletion:/)).toHaveTextContent("Deletion: Withheld");
      },
    );
    expect(sent()).toEqual(
      Array(2).fill({
        org: "acme",
        namespace: ROLE_NAMESPACE,
        sources: ["runbooks"],
        fields: ["clocks", "mode"],
        include_items: false,
      }),
    );
  });

  // Fails when the details' read again, as after a new mode, leaves the tier of the mode
  // it replaced, or a draw of the same read reads the card again.
  it("reads the clocks and the tier again with each read of the details", async () => {
    const { rerender } = render(overview());
    expect(await screen.findByText("Recent copies", {}, { timeout: 5000 })).toBeInTheDocument();
    answer = () => Response.json({ ...ADMIN_PAGE, sources: [{ ...CLOCKS, quality_tier: "live" }] });
    rerender(overview());
    rerender(overview(DETAIL, undefined, 1));
    expect(await screen.findByText("Live")).toBeInTheDocument();
    expect(screen.queryByText("Recent copies")).toBeNull();
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  // Fails when Edit card… shows without the administrator's handler, or does not call it.
  it("offers Edit card… to the place's administrator alone", async () => {
    const onEditCard = vi.fn();
    const user = userEvent.setup();
    const { baseElement, unmount } = render(overview(DETAIL, onEditCard));
    await screen.findByText(/^Content:/, {}, { timeout: 5000 });
    expect(await axeViolations(baseElement)).toEqual([]);
    await user.click(screen.getByRole("button", { name: "Edit card…" }));
    expect(onEditCard).toHaveBeenCalledTimes(1);
    unmount();
    render(overview(DETAIL));
    await screen.findByText(/^Content:/, {}, { timeout: 5000 });
    expect(screen.queryByRole("button", { name: "Edit card…" })).toBeNull();
  });

  // Fails when a reader is not told a source's environment tier, or a source with none
  // on a deployment with none shows a tier row.
  it("shows every reader the source's environment tier, and no row while neither states one", async () => {
    const held = {
      ...DETAIL,
      tier: "staging",
      tier_check: { state: "mismatch", tier: "staging", deployment_tier: "production" },
    };
    render(overview(held));
    await vi.waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(1));
    expect(screen.getByText("Environment tier")).toBeInTheDocument();
    expect(
      screen.getByText(/^Sync stopped: tier staging does not match this production deployment\./),
    ).toBeInTheDocument();
    cleanup();
    render(overview(DETAIL));
    expect(screen.queryByText("Environment tier")).toBeNull();
  });

  // Fails when a server a release behind (no card, no catalogue) leaves a line of the card,
  // or the rest of the Overview is lost.
  it("shows no card line from a server without the card or the catalogue", async () => {
    answer = () => Response.json({ detail: { code: "UNKNOWN_OP" } }, { status: 404 });
    render(overview({ ...DETAIL, card: undefined }));
    await vi.waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(1));
    expect(await screen.findByText("Documents")).toBeInTheDocument();
    expect(screen.queryByRole("heading", { name: "Card" })).toBeNull();
    expect(screen.queryByText(/^Content:/)).toBeNull();
    expect(screen.queryByText(CLOCKS_UNREAD)).toBeNull();
  });

  // Fails when a card the server could not read is not said to be unread, or offers Edit
  // card…, whose blank card would replace the stored lists on save.
  it("says the card could not be read and offers no Edit card…", async () => {
    render(overview({ ...DETAIL, card: null }, vi.fn()));
    expect(await screen.findByText(CARD_NOT_READ)).toBeInTheDocument();
    await screen.findByText(/^Content:/, {}, { timeout: 5000 });
    expect(screen.queryByRole("button", { name: "Edit card…" })).toBeNull();
  });

  // Fails when a failed read hides its request id, or takes the card's other lines with it.
  it("says the clocks could not be read, with the request id", async () => {
    answer = () => Response.json({ detail: "boom" }, { status: 500, headers: { "X-Request-Id": "req-123" } });
    render(overview());
    expect(await screen.findByText(CLOCKS_UNREAD, {}, { timeout: 5000 })).toBeInTheDocument();
    expect(screen.getByText("request id req-123")).toBeInTheDocument();
    expect(screen.getByText(CARD.description)).toBeInTheDocument();
  });
});

const HINTED = "2026-12-01T09:30:00Z";
/** The Overview of DETAIL with the sync block `sync`, for `renderAsRoles`. */
const synced = (sync: KnowledgeSourceSync) => () => overview({ ...DETAIL, sync });
/** The labels of the Overview's rows, in order. */
const labels = () => Array.from(document.querySelectorAll("dt"), (dt) => dt.textContent);

describe("Overview's Last hint", () => {
  it("shows an administrator the time and the share right after Last sync", async () => {
    await renderAsRoles(
      synced({ ...DETAIL.sync, last_hint_at: HINTED, hint_share: 0.42 }),
      ["admin"],
      async (_role, view) => {
        const shown = labels();
        expect(shown[shown.indexOf("Last sync") + 1]).toBe("Last hint");
        const row = view.getByText("Last hint").nextElementSibling;
        expect(row?.querySelector("time")).toHaveAttribute("datetime", "2026-12-01T09:30:00.000Z");
        expect(row).toHaveTextContent(/ · 42% first seen by a hint$/);
        expect(await axeViolations(document.body)).toEqual([]);
      },
    );
  });

  it("shows the time alone while no share is counted", async () => {
    await renderAsRoles(
      synced({ ...DETAIL.sync, last_hint_at: HINTED, hint_share: null }),
      ["admin"],
      (_role, view) => {
        const row = view.getByText("Last hint").nextElementSibling;
        expect(row?.querySelector("time")).not.toBeNull();
        expect(row).not.toHaveTextContent("first seen");
      },
    );
  });

  it("shows a viewer and an older server's details no Last hint", async () => {
    // The server sends a viewer an empty time; an older server sends neither field.
    for (const sync of [{ ...DETAIL.sync, last_hint_at: "", hint_share: null }, DETAIL.sync]) {
      await renderAsRoles(synced(sync), ["viewer", "admin"], (_role, view) => {
        expect(view.getByText("Last sync")).toBeInTheDocument();
        expect(view.queryByText("Last hint")).toBeNull();
      });
    }
  });
});

const LIMITS = { per_item: 3, timeout_s: 10, max_chars: 10000 };
const UNFURL = {
  hosts: ["docs.example.com", "wiki.example.com"],
  per_item: 2,
  timeout_s: 10,
  max_chars: 10000,
  key_pattern_count: 1,
  limits: LIMITS,
  readable: true,
  active: true,
};

function withUnfurl(detail: KnowledgeSourceDetail, onEditUnfurl?: () => void) {
  return (
    <main>
      <Overview
        org="acme"
        namespace={ROLE_NAMESPACE}
        detail={detail}
        view={detailView(detail, "namespace")}
        version={0}
        onEditUnfurl={onEditUnfurl}
      />
    </main>
  );
}

/** The unfurl row's value: the <dd> after its label. */
const unfurlRow = () => screen.getByText("Unfurl links").nextElementSibling;

describe("the Overview's unfurl row", () => {
  // Fails when a reader of a source that takes the option misses its hosts, the limits in
  // force, the last sync's counts or when a change applies, or Edit… shows without the
  // administrator's handler.
  it("shows every reader the hosts, the limits in force and the last sync's counts", async () => {
    const onEditUnfurl = vi.fn();
    const detail = {
      ...DETAIL,
      unfurl: UNFURL,
      sync: { ...DETAIL.sync, unfurl: { fetched: 4, capability_url: 1, not_allowlisted: 2 } },
    };
    const { baseElement, unmount } = render(withUnfurl(detail, onEditUnfurl));
    await screen.findByText(/^Content:/, {}, { timeout: 5000 });
    expect(
      screen.getByText("docs.example.com, wiki.example.com · 2 links per item, 10 s, 10,000 characters per page"),
    ).toBeInTheDocument();
    expect(screen.getByText("Last sync: 4 fetched, 1 skipped (capability URL), 2 not on the list")).toBeInTheDocument();
    expect(screen.getByText(/^Applies to each item the next time it changes/)).toBeInTheDocument();
    expect(await axeViolations(baseElement)).toEqual([]);
    await userEvent.click(screen.getByRole("button", { name: "Edit unfurl links" }));
    expect(onEditUnfurl).toHaveBeenCalledTimes(1);
    unmount();
    render(withUnfurl(detail));
    await screen.findByText(/^Content:/, {}, { timeout: 5000 });
    expect(screen.queryByRole("button", { name: "Edit unfurl links" })).toBeNull();
  });

  // Fails when a source with no option, an option whose per-item limit is 0, or one the
  // server cannot read reads as unfurling.
  it("says when nothing is unfurled", async () => {
    const { rerender } = render(withUnfurl(DETAIL));
    await screen.findByText(/^Content:/, {}, { timeout: 5000 });
    expect(unfurlRow()).toHaveTextContent(/^Off(Applies|$)/);
    rerender(withUnfurl({ ...DETAIL, unfurl: { ...UNFURL, per_item: 0, active: false } }));
    expect(screen.getByText("Off (per-item limit 0): docs.example.com, wiki.example.com")).toBeInTheDocument();
    rerender(withUnfurl({ ...DETAIL, unfurl: { ...UNFURL, hosts: [], readable: false, active: false } }));
    expect(screen.getByText(/^The unfurl setting cannot be read; nothing is unfurled\./)).toBeInTheDocument();
  });

  // Fails when an assigned source, whose worker writes its items one by one, shows no line
  // where its counts are, or a source whose copies live elsewhere shows the row at all.
  it("says an assigned source counts per document, and shows no row on a mirrored source", async () => {
    const assigned = {
      ...DETAIL,
      kind: "mcp",
      credential_mode: "worker",
      worker_subject: "svc:reader",
      managed_by: "user:ann",
      unfurl: UNFURL,
    };
    const { rerender } = render(withUnfurl(assigned));
    expect(screen.getByText(/^Counts are kept per document for this source/)).toBeInTheDocument();
    rerender(withUnfurl({ ...DETAIL, credential_mode: "connected", access: "mirrored", unfurl: UNFURL }, vi.fn()));
    await screen.findByText(/^Content:/, {}, { timeout: 5000 });
    expect(screen.queryByText("Unfurl links")).toBeNull();
    expect(screen.queryByRole("button", { name: "Edit unfurl links" })).toBeNull();
  });
});

/** The value beside a label of the Overview's list: the <dd> after its <dt>. */
const rowValue = (label: string) => screen.getByText(label, { selector: "dt" }).nextElementSibling;

describe("the Overview's terms and window", () => {
  // Fails when an attested Drive source that keeps no window shows a window beside its
  // lifted terms, or one that sets its own window loses its row.
  it("shows an attested source's lifted terms, and a window only when it sets one", async () => {
    const attested: KnowledgeSourceDetail = {
      ...DETAIL,
      terms_attested_at: "2026-12-02T09:00:00Z",
      kind_options: { include_comments: false, rolling_days: null, rolling_rederive: null },
    };
    const { rerender } = render(overview(attested));
    await screen.findByText(/^Content:/, {}, { timeout: 5000 });
    expect(rowValue("Terms")).toHaveTextContent("No limit (attested Dec 2, 2026)");
    expect(screen.queryByText("Derived copies", { selector: "dt" })).toBeNull();
    rerender(overview({ ...attested, kind_options: { rolling_days: 60, rolling_rederive: true } }));
    expect(rowValue("Derived copies")).toHaveTextContent("Copies re-derived before they are 60 days old");
    expect(rowValue("Terms")).toHaveTextContent("No limit (attested Dec 2, 2026)");
  });
});
