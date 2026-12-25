import { cleanup, render, screen } from "../../test/rtl";
import { afterEach, describe, expect, it } from "vitest";
import type { KnowledgeSourceDetail, SourceCaller } from "../../lib/knowledgeSources";
import {
  ALL_READ,
  NOT_COUNTED_YET,
  PRIVATE_ONLY,
  UNREAD_FAILED,
  type KnowledgeSourceUnread,
} from "../../lib/sourceUnread";
import { axeViolations } from "../../test/axe";
import { Coverage } from "./Coverage";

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

function show(detail: KnowledgeSourceDetail, caller: SourceCaller = ADMIN) {
  return render(
    <Coverage
      org="acme"
      namespace="docs"
      detail={detail}
      caller={caller}
      hidden={false}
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
