import userEvent from "@testing-library/user-event";
import { cleanup, render, screen } from "../../test/rtl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { KnowledgeSourceDetail, SourceCaller } from "../../lib/knowledgeSources";
import {
  ALL_READ,
  NOT_COUNTED_YET,
  PRIVATE_ONLY,
  UNREAD_FAILED,
  type KnowledgeSourceUnread,
} from "../../lib/sourceUnread";
import { axeViolations } from "../../test/axe";
import { renderAsRoles, ROLE_NAMESPACE } from "../../test/renderAsRoles";
import { SourceDetailsDialog } from "../SourceDetailsDialog";
import { CHECK_A_LINK, Coverage } from "./Coverage";

const READER: SourceCaller = { subject: "rae", admin: false, writer: false, platformAdmin: false, closed: false };
const ADMIN: SourceCaller = { ...READER, subject: "ada", admin: true, writer: true };

const DETAIL: KnowledgeSourceDetail = {
  name: "design-docs",
  kind: "gdrive",
  credential_mode: "shared",
  access: "namespace",
  config: {},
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
};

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

function show(detail: KnowledgeSourceDetail, caller: SourceCaller = ADMIN, hidden = false) {
  return render(
    <Coverage
      org="acme"
      namespace="docs"
      detail={detail}
      caller={caller}
      hidden={hidden}
      onWaitingChanged={() => {}}
      channels={{
        busy: null,
        expired: false,
        headingId: "channels",
        rowRef: () => {},
        onReadAgain: () => {},
        onRemove: () => {},
      }}
    />,
  );
}

const heading = () => screen.queryByRole("heading", { name: /Not read/ });

describe("Coverage, Not read", () => {
  afterEach(cleanup);

  it("shows an admin each reason in words with its id, unknown counts and a keep-out line with no address", async () => {
    const { container } = show({ ...DETAIL, unread: UNREAD });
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
    show({ ...DETAIL, unread: { ...UNREAD, items } });
    expect(heading()!.closest("section")).toHaveTextContent("entry sx_1, date unknown, 1 document");
  });

  it("says a listing was not counted yet, and why when the read failed", () => {
    show({ ...DETAIL, unread: null });
    const section = heading()!.closest("section")!;
    expect(section).toHaveTextContent(NOT_COUNTED_YET);
    expect(section).not.toHaveTextContent(UNREAD_FAILED);
    cleanup();
    show({ ...DETAIL, unread: null, degraded: ["knowledge.source.inspect: unread_failed (RuntimeError)"] });
    expect(heading()!.closest("section")).toHaveTextContent(UNREAD_FAILED);
  });

  it("says every item was read when nothing is counted", () => {
    show({ ...DETAIL, unread: { ...UNREAD, counts: {}, uncounted: [], items: [] } });
    expect(heading()!.closest("section")).toHaveTextContent(ALL_READ);
  });

  it("tells an admin below platform admin that a private source's record is for platform admins, never all read", () => {
    show({ ...DETAIL, access: "mirrored", unread: { listing_id: "", at: "", counts: {}, private_only: true } });
    const section = heading()!.closest("section")!;
    expect(section).toHaveTextContent(PRIVATE_ONLY);
    expect(section).not.toHaveTextContent(ALL_READ);
  });

  it("draws no section for an answer without the field, nor for a reader", () => {
    show(DETAIL);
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
    if (path !== INSPECT) return json({ detail: { code: "NOT_FOUND", message: "unknown" } }, 404);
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

  // Fails when the Not read section makes a request of its own, or an admin's details read
  // more than a viewer's to draw it.
  it("reads the one inspect answer for a viewer as for an admin, and nothing else", async () => {
    inspected = { ...DETAIL, unread: UNREAD };
    for (const [role, caller] of [
      ["viewer", READER],
      ["admin", ADMIN],
    ] as const) {
      fetchMock.mockClear();
      await renderAsRoles(details(caller), [role], async (_role, view) => {
        await view.findByRole("heading", { name: "Coverage" });
        expect(view.queryByRole("heading", { name: /Not read/ }) !== null, role).toBe(role === "admin");
        expect(
          fetchMock.mock.calls.map(([path]) => path),
          role,
        ).toEqual([INSPECT]);
      });
    }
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
    show(DETAIL);
    expect(button()).not.toBeNull();
    cleanup();
    show(DETAIL, READER);
    expect(button()).toBeNull();
    cleanup();
    show(DETAIL, ADMIN, true);
    expect(button()).toBeNull();
  });

  it("opens the dialog over the details", async () => {
    show(DETAIL);
    await userEvent.setup().click(button()!);
    expect(await screen.findByRole("dialog", { name: "Check a link" })).toBeInTheDocument();
  });
});
