import { cleanup, render, screen, within } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { AccessRule, HeldDocument, KnowledgeSourceDetail } from "../lib/knowledgeSources";
import { axeViolations } from "../test/axe";
import * as api from "../api/knowledgeSources";
import { SourceDetailsDialog } from "./SourceDetailsDialog";

const DETAIL: KnowledgeSourceDetail = {
  name: "design-docs",
  kind: "gdrive",
  credential_mode: "shared",
  access: "namespace",
  config: { folder_ids: ["abc", "def"] },
  created_by: "alice",
  created_at: "",
  sync: {
    requested_at: "",
    last_synced_at: "",
    status: "failed",
    documents_seen: 0,
    changed: 0,
    removed: 0,
    unconverted: 0,
    unconverted_reasons: {},
    skipped: 0,
    error: "http_403",
  },
  documents: [{ source_uri: "a.md", title: "Runbook", source_revision: "1", ingested_at: "2000-01-01 00:00:00" }],
};

vi.mock("../api/knowledgeSources", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api/knowledgeSources")>()),
  inspectKnowledgeSource: vi.fn(),
}));

beforeEach(() => vi.mocked(api.inspectKnowledgeSource).mockResolvedValue(DETAIL));
afterEach(() => cleanup());

describe("SourceDetailsDialog", () => {
  it("shows the source's settings, its last sync and the documents it wrote", async () => {
    render(
      <SourceDetailsDialog org="acme" namespace="code-x" name="design-docs" noun="repository" onClose={() => {}} />,
    );
    expect(await screen.findByText("abc, def")).toBeInTheDocument();
    expect(screen.getByText("http_403")).toBeInTheDocument();
    expect(screen.getByText("Runbook")).toBeInTheDocument();
    expect(screen.getByText("Sync failed")).toBeInTheDocument();
  });

  it("shows another person's connected source's hidden details as not available", async () => {
    vi.mocked(api.inspectKnowledgeSource).mockResolvedValueOnce({
      ...DETAIL,
      credential_mode: "connected",
      access: "mirrored",
      owned_by_caller: false,
      created_by: "",
      items: [],
      config: {},
      documents: [],
      sync: { ...DETAIL.sync, status: "", error: "", last_synced_at: "" },
    });
    render(
      <SourceDetailsDialog org="acme" namespace="code-x" name="design-docs" noun="repository" onClose={() => {}} />,
    );
    expect(await screen.findByText("The documents are not available to you.")).toBeInTheDocument();
    expect(screen.getAllByText("Not available to you")).toHaveLength(3);
    expect(screen.queryByText("Never synced")).toBeNull();
    expect(screen.queryByText("No document yet.")).toBeNull();
  });

  it("shows a crawl source's withheld details as not available, not as never synced", async () => {
    vi.mocked(api.inspectKnowledgeSource).mockResolvedValueOnce({
      ...DETAIL,
      credential_mode: "crawl",
      access: "mirrored",
      created_by: "",
      items: [],
      config: {},
      documents: [],
      sync: { ...DETAIL.sync, status: "", error: "", last_synced_at: "" },
    });
    render(
      <SourceDetailsDialog org="acme" namespace="code-x" name="design-docs" noun="repository" onClose={() => {}} />,
    );
    expect(await screen.findByText("The documents are not available to you.")).toBeInTheDocument();
    expect(screen.getAllByText("Not available to you")).toHaveLength(3);
    expect(screen.queryByText("Never synced")).toBeNull();
  });

  it.each([
    ["a worker connection", { credential_mode: "worker", kind: "mcp" }],
    ["a shared row carrying the worker kind", { kind: "mcp" }],
  ])("shows %s's details as not shown, not as never synced", async (_name, change) => {
    vi.mocked(api.inspectKnowledgeSource).mockResolvedValueOnce({
      ...DETAIL,
      ...change,
      created_by: "",
      items: [],
      config: {},
      documents: [],
      sync: { ...DETAIL.sync, status: "", error: "", last_synced_at: "" },
    });
    render(
      <SourceDetailsDialog org="acme" namespace="code-x" name="design-docs" noun="repository" onClose={() => {}} />,
    );
    expect(await screen.findByText("A worker source's documents are not shown.")).toBeInTheDocument();
    expect(screen.getAllByText("Not shown for worker sources")).toHaveLength(3);
    expect(screen.queryByText("Never synced")).toBeNull();
  });

  it("tells an owner the server could not verify their access", async () => {
    vi.mocked(api.inspectKnowledgeSource).mockResolvedValueOnce({
      ...DETAIL,
      credential_mode: "connected",
      access: "mirrored",
      owned_by_caller: true,
      created_by: "",
      items: [],
      config: {},
      documents: [],
      sync: { ...DETAIL.sync, status: "", error: "", last_synced_at: "" },
      access_rule: {
        reader_policy: "source_permission_checked",
        reason: "",
        stores_copy: true,
        later_matches: null,
        limits: [],
      },
    });
    render(
      <SourceDetailsDialog org="acme" namespace="code-x" name="design-docs" noun="repository" onClose={() => {}} />,
    );
    expect(await screen.findByText("Your access to this source could not be verified.")).toBeInTheDocument();
    expect(screen.getAllByText("Your access to this source could not be verified")).toHaveLength(3);
    expect(screen.queryByText("Not available to you")).toBeNull();
    // The provider answers no live search for an owner the server could not verify.
    expect(rowLines("Copies")).toEqual(["Loom keeps a copy of each document."]);
    expect(screen.queryByText(OWNER_LIVE)).toBeNull();
  });

  it("words the last turn as the source row does, and shows an ok turn's note as a note", async () => {
    vi.mocked(api.inspectKnowledgeSource).mockResolvedValueOnce({
      ...DETAIL,
      sync: { ...DETAIL.sync, status: "ok", error: "3 files too large" },
    });
    render(
      <SourceDetailsDialog org="acme" namespace="code-x" name="design-docs" noun="repository" onClose={() => {}} />,
    );
    expect(await screen.findByText(/Synced with a note/)).toBeInTheDocument();
    expect(screen.getByText("Note")).toBeInTheDocument();
    expect(screen.getByText("3 files too large")).toBeInTheDocument();
    expect(screen.queryByText("Error")).toBeNull();
  });

  it("shows a synced source's last turn time beside its badge", async () => {
    vi.mocked(api.inspectKnowledgeSource).mockResolvedValueOnce({
      ...DETAIL,
      sync: { ...DETAIL.sync, status: "ok", error: "", last_synced_at: "2000-01-01 00:00:00" },
    });
    render(
      <SourceDetailsDialog org="acme" namespace="code-x" name="design-docs" noun="repository" onClose={() => {}} />,
    );
    const lastSync = await screen.findByText(/· Synced/);
    expect(lastSync.textContent).toContain("2000");
  });

  it("shows what a source of items reads, which its config form cannot hold", async () => {
    vi.mocked(api.inspectKnowledgeSource).mockResolvedValueOnce({
      ...DETAIL,
      config: {},
      items: [
        { type: "folder", id: "abc", recursive: true },
        { type: "filter", name_contains: "Roadmap" },
        { type: "shared_drive", id: "0AbC" },
      ],
      include: ["docs", "pdf"],
    });
    render(
      <SourceDetailsDialog org="acme" namespace="code-x" name="design-docs" noun="repository" onClose={() => {}} />,
    );
    expect(await screen.findByText("Folder abc (with subfolders)")).toBeInTheDocument();
    expect(screen.getByText("Files matching name contains: Roadmap")).toBeInTheDocument();
    expect(screen.getByText("Shared drive 0AbC")).toBeInTheDocument();
    expect(screen.getByText("docs, pdf")).toBeInTheDocument();
  });

  it("shows a recording source's config, which answers no items", async () => {
    vi.mocked(api.inspectKnowledgeSource).mockResolvedValueOnce({
      ...DETAIL,
      kind: "recording",
      config: { provider: "zoom", ids: ["123456789"] },
      items: [],
      include: [],
    });
    render(
      <SourceDetailsDialog org="acme" namespace="code-x" name="design-docs" noun="repository" onClose={() => {}} />,
    );
    expect(await screen.findByText("123456789")).toBeInTheDocument();
    expect(screen.getByText("zoom")).toBeInTheDocument();
  });

  const TOKEN =
    "An agent's or a service account's token reads as no person: it gets only what the provider shares with anyone.";
  const OWNER_LIVE = "As its owner you also get live results from the provider in your own searches.";
  /** The texts of the row under `label`, one per line it shows. */
  function rowLines(label: string): string[] {
    const value = screen.getByText(label).nextElementSibling;
    return [...(value?.children ?? [])].map((line) => line.textContent ?? "");
  }
  const collection = () =>
    render(
      <SourceDetailsDialog org="acme" namespace="col-team" name="design-docs" noun="collection" onClose={() => {}} />,
    );

  it("words the Access row from the server's rule", async () => {
    // The stored `access` disagrees with the rule: the row follows the rule.
    vi.mocked(api.inspectKnowledgeSource).mockResolvedValueOnce({
      ...DETAIL,
      access: "namespace",
      credential_mode: "connected",
      owned_by_caller: true,
      items: [{ type: "folder", id: "abc" }],
      access_rule: {
        reader_policy: "source_permission_checked",
        reason: "",
        stores_copy: true,
        later_matches: true,
        limits: ["groups_not_expanded", "link_shares_not_read"],
      },
    });
    collection();
    await screen.findByText("Runbook");
    expect(rowLines("Access")).toEqual([
      "Someone reads a copy only if they can see this collection and the provider's permissions, as Loom last listed them, also admit them.",
      "A file shared only with a group is shown to no one through that group.",
      "A file shared only by link is shown to no one through the link.",
      TOKEN,
    ]);
    expect(rowLines("Copies")).toEqual([
      "Loom keeps a copy of each document.",
      "Documents that match later are imported too.",
      OWNER_LIVE,
    ]);
    expect(screen.queryByText(/read this destination/)).toBeNull();
  });

  it("words a shared source's rule without the token line or the owner's live results", async () => {
    vi.mocked(api.inspectKnowledgeSource).mockResolvedValueOnce({
      ...DETAIL,
      access: "mirrored",
      access_rule: {
        reader_policy: "collection_wide",
        reason: "",
        stores_copy: true,
        later_matches: false,
        limits: [],
      },
    });
    render(
      <SourceDetailsDialog org="acme" namespace="code-x" name="design-docs" noun="repository" onClose={() => {}} />,
    );
    await screen.findByText("Runbook");
    expect(rowLines("Access")).toEqual([
      "Everyone who can see this repository can read the copies. The provider's permissions are not checked.",
    ]);
    expect(rowLines("Copies")).toEqual([
      "Loom keeps a copy of each document.",
      "Only the files selected are imported.",
    ]);
    expect(screen.queryByText(/Provider access must be verified/)).toBeNull();
  });

  it("a connected page-store source reads as its owner's alone", async () => {
    // Another reader's view: the server withholds the items, so it answers no later matches.
    vi.mocked(api.inspectKnowledgeSource).mockResolvedValueOnce({
      ...DETAIL,
      kind: "notion",
      credential_mode: "connected",
      access: "mirrored",
      owned_by_caller: false,
      created_by: "",
      items: [],
      config: {},
      documents: [],
      access_rule: { reader_policy: "owner_only", reason: "", stores_copy: true, later_matches: null, limits: [] },
    });
    collection();
    await screen.findByText("The documents are not available to you.");
    expect(rowLines("Access")).toEqual([
      "Only the source's owner reads the copies, whoever can see this collection.",
      TOKEN,
    ]);
    expect(rowLines("Copies")).toEqual(["Loom keeps a copy of each document."]);
    expect(screen.queryByText(/readers whose access Loom can verify/)).toBeNull();
    expect(screen.queryByText(/Provider access must be verified/)).toBeNull();
    expect(screen.queryByText(OWNER_LIVE)).toBeNull();
  });

  it("tells nobody of live results while the server says nobody reads the copies", async () => {
    vi.mocked(api.inspectKnowledgeSource).mockResolvedValueOnce({
      ...DETAIL,
      credential_mode: "connected",
      access: "mirrored",
      owned_by_caller: true,
      items: [{ type: "folder", id: "abc" }],
      access_rule: {
        reader_policy: "unavailable",
        reason: "mirrored_sources_off",
        stores_copy: true,
        later_matches: true,
        limits: [],
      },
    });
    collection();
    await screen.findByText("Runbook");
    expect(rowLines("Access")).toEqual([
      "Nobody can read the copies: an operator of this deployment has permission-checked sources turned off.",
    ]);
    expect(rowLines("Copies")).toEqual([
      "Loom keeps a copy of each document.",
      "Documents that match later are imported too.",
    ]);
  });

  it.each([
    ["no rule", undefined],
    ["a rule it does not state", { reader_policy: "not_stated", reason: "", stores_copy: null, later_matches: null }],
  ] as const)("says the server does not say when %s is answered", async (_name, access_rule) => {
    for (const access of ["namespace", "mirrored"]) {
      vi.mocked(api.inspectKnowledgeSource).mockResolvedValueOnce({
        ...DETAIL,
        access,
        credential_mode: "connected",
        owned_by_caller: true,
        items: [{ type: "folder", id: "abc" }],
        access_rule,
      });
      collection();
      await screen.findByText("Runbook");
      expect(rowLines("Access")).toEqual(["This server does not say who can read the copies."]);
      // No fact about the copies was answered, so the row is left out.
      expect(screen.queryByText("Copies")).toBeNull();
      expect(screen.queryByText(OWNER_LIVE)).toBeNull();
      cleanup();
    }
  });

  it("says a policy it does not know is one it does not know", async () => {
    vi.mocked(api.inspectKnowledgeSource).mockResolvedValueOnce({
      ...DETAIL,
      access_rule: { reader_policy: "a_later_policy", reason: "", stores_copy: true, later_matches: null, limits: [] },
    });
    collection();
    await screen.findByText("Runbook");
    expect(rowLines("Access")).toEqual(["This server states a rule this dashboard does not know."]);
    expect(rowLines("Copies")).toEqual(["Loom keeps a copy of each document."]);
  });

  /** A source worker's registration as any reader of the collection is answered it. */
  const WORKER: KnowledgeSourceDetail = {
    ...DETAIL,
    kind: "mcp",
    credential_mode: "worker",
    access: "mirrored",
    created_by: "",
    items: [],
    config: {},
    documents: [],
    sync: { ...DETAIL.sync, status: "", error: "", last_synced_at: "" },
    worker: { mode: "live", interval_seconds: null, resource_count: 2 },
  };
  const SELECTED = "Only the selected resources; nothing is added later.";
  async function workerRule(access_rule: AccessRule, worker = WORKER.worker) {
    vi.mocked(api.inspectKnowledgeSource).mockResolvedValueOnce({ ...WORKER, worker, access_rule });
    collection();
    await screen.findByText("A worker source's documents are not shown.");
  }

  it("words current team access", async () => {
    await workerRule({
      reader_policy: "current_team_access",
      reason: "",
      stores_copy: false,
      later_matches: false,
      limits: [],
    });
    expect(rowLines("Access")).toEqual([
      "The source's owner reads it, and each member of this collection who links their own account reads it through that account.",
    ]);
    expect(rowLines("Copies")).toEqual(["Read from the provider when asked; no copy is kept.", SELECTED]);
  });

  it("says read live, no copy stored", async () => {
    await workerRule({ reader_policy: "owner_only", reason: "", stores_copy: false, later_matches: false, limits: [] });
    // No copy exists, so the sentence names none, and no token line: a worker source
    // has no permission listing.
    expect(rowLines("Access")).toEqual(["Only the source's owner reads it, whoever can see this collection."]);
    expect(rowLines("Copies")).toEqual(["Read from the provider when asked; no copy is kept.", SELECTED]);
    expect(screen.queryByText(TOKEN)).toBeNull();
    expect(screen.queryByText(OWNER_LIVE)).toBeNull();
    cleanup();
    // A snapshot keeps one.
    await workerRule(
      { reader_policy: "owner_only", reason: "", stores_copy: true, later_matches: false, limits: [] },
      { mode: "snapshot", interval_seconds: null, resource_count: 2 },
    );
    expect(rowLines("Access")).toEqual(["Only the source's owner reads the copies, whoever can see this collection."]);
    expect(rowLines("Copies")).toEqual(["Loom keeps a copy of each document.", SELECTED]);
  });

  it("words copies turned off", async () => {
    await workerRule(
      {
        reader_policy: "unavailable",
        reason: "worker_copies_off",
        stores_copy: null,
        later_matches: false,
        limits: [],
      },
      { mode: "snapshot", interval_seconds: null, resource_count: 2 },
    );
    expect(rowLines("Access")).toEqual([
      "Nobody can read this source: an operator of this deployment has stored copies of worker sources turned off.",
    ]);
    // A copy written earlier may still be stored, so the row claims neither state.
    expect(rowLines("Copies")).toEqual([SELECTED]);
  });

  it("words a paused source", async () => {
    await workerRule({
      reader_policy: "unavailable",
      reason: "worker_paused",
      stores_copy: false,
      later_matches: false,
      limits: [],
    });
    expect(rowLines("Access")).toEqual(["Nobody can read this source while it is paused."]);
    cleanup();
    // A registration the server cannot read states no rule, and no fact about a copy.
    await workerRule({ reader_policy: "not_stated", reason: "", stores_copy: null, later_matches: null, limits: [] });
    expect(rowLines("Access")).toEqual(["This server does not say who can read the copies."]);
    expect(screen.queryByText("Copies")).toBeNull();
  });

  const CHECKED: AccessRule = {
    reader_policy: "source_permission_checked",
    reason: "",
    stores_copy: true,
    later_matches: true,
    limits: [],
  };
  /** A connected folder-store source as its verified owner reads it, synced once. */
  const OWNED: KnowledgeSourceDetail = {
    ...DETAIL,
    credential_mode: "connected",
    access: "mirrored",
    owned_by_caller: true,
    items: [{ type: "folder", id: "abc" }],
    sync: { ...DETAIL.sync, status: "ok", error: "", last_synced_at: "2000-01-01 00:00:00" },
    access_rule: CHECKED,
  };
  const NOT_CURRENT =
    "Nobody can read these copies now: no current listing of the provider's permissions vouches for them. Sync now, on the source's row, starts one.";
  const UNREAD = "Could not be read. Open the source again in a moment.";

  it("words the Permissions row for each state", async () => {
    for (const [change, lines] of [
      [{ permission_evidence: "fresh" }, ["Current."]],
      [{ permission_evidence: "stale" }, ["Not current", NOT_CURRENT]],
      [{ permission_evidence: "unknown" }, [UNREAD]],
      // An owner the server answers no state to, and a server that has no such field.
      [{ permission_evidence: "" }, ["Not stated for now."]],
      [{}, ["Not stated for now."]],
      // A page store's connected source is its owner's alone, and has the state too.
      [{ permission_evidence: "fresh", access_rule: { ...CHECKED, reader_policy: "owner_only" } }, ["Current."]],
    ] as const) {
      vi.mocked(api.inspectKnowledgeSource).mockResolvedValueOnce({ ...OWNED, ...change });
      collection();
      await screen.findByText("Runbook");
      expect(rowLines("Permissions")).toEqual(lines);
      // The row sits under Access, and the field's wire name is never printed.
      expect(screen.getByText("Access").nextElementSibling?.nextElementSibling?.textContent).toBe("Permissions");
      expect(document.body.textContent).not.toContain("permission_evidence");
      cleanup();
    }
  });

  it("a source never synced reads as not listed yet", async () => {
    vi.mocked(api.inspectKnowledgeSource).mockResolvedValueOnce({
      ...OWNED,
      permission_evidence: "stale",
      documents: [],
      sync: { ...OWNED.sync, status: "", last_synced_at: "" },
    });
    collection();
    await screen.findByText("No document yet.");
    expect(rowLines("Permissions")).toEqual([
      "Not listed yet. Nobody can read the copies until the first sync completes.",
    ]);
    expect(screen.queryByText("Not current")).toBeNull();
  });

  it("a reader who is not the owner is told the owner sees it", async () => {
    vi.mocked(api.inspectKnowledgeSource).mockResolvedValueOnce({
      ...OWNED,
      owned_by_caller: false,
      created_by: "",
      items: [],
      config: {},
      documents: [],
      sync: { ...OWNED.sync, status: "", last_synced_at: "" },
      access_rule: { ...CHECKED, later_matches: null },
      permission_evidence: "",
    });
    collection();
    await screen.findByText("The documents are not available to you.");
    expect(rowLines("Permissions")).toEqual(["Shown to the source's owner."]);
  });

  it("an unknown code never reads as current", async () => {
    vi.mocked(api.inspectKnowledgeSource).mockResolvedValueOnce({ ...OWNED, permission_evidence: "a_later_code" });
    collection();
    await screen.findByText("Runbook");
    expect(rowLines("Permissions")).toEqual([UNREAD]);
    expect(screen.queryByText("Current.")).toBeNull();
    expect(document.body.textContent).not.toContain("a_later_code");
  });

  it("shows no Permissions row for a source with no state, or one the server answers no state of", async () => {
    for (const change of [
      // Every reader of the place reads a shared source's copies: no listing decides anything.
      { permission_evidence: "fresh" },
      { access_rule: { ...CHECKED, reader_policy: "collection_wide" }, permission_evidence: "fresh" },
      // A source no person owns, as a reader who is no administrator and an older server
      // answer it: no state, so no row.
      { access: "mirrored", access_rule: CHECKED, permission_evidence: "" },
      { access: "mirrored", access_rule: CHECKED },
      { access: "mirrored", access_rule: CHECKED, credential_mode: "crawl", items: OWNED.items },
      // Nobody reads the copies here, so no listing vouches for anything.
      {
        access: "mirrored",
        access_rule: { ...CHECKED, reader_policy: "unavailable", reason: "auth_off" },
        permission_evidence: "fresh",
      },
      {
        ...OWNED,
        access_rule: { ...CHECKED, reader_policy: "unavailable", reason: "auth_off" },
        permission_evidence: "fresh",
      },
      { ...OWNED, access_rule: undefined, permission_evidence: "fresh" },
    ]) {
      vi.mocked(api.inspectKnowledgeSource).mockResolvedValueOnce({ ...DETAIL, ...change });
      collection();
      await screen.findByText("Runbook");
      expect(screen.queryByText("Permissions")).toBeNull();
      expect(screen.queryByText("Current.")).toBeNull();
      cleanup();
    }
  });

  const UNOWNED_NOT_CURRENT =
    "Nobody can read these copies now: no current listing of the provider's permissions vouches for them. A sync that completes its listing makes them current.";

  it("an administrator reads Not current on a crawl source", async () => {
    // A crawl source as an administrator who is no operator reads it: its details are
    // withheld, sync times included, and its state is answered.
    const crawl = {
      ...DETAIL,
      credential_mode: "crawl",
      access: "mirrored",
      created_by: "",
      items: [],
      config: {},
      documents: [],
      sync: { ...DETAIL.sync, status: "", error: "", last_synced_at: "" },
      access_rule: { ...CHECKED, later_matches: null },
    };
    for (const [code, lines] of [
      ["stale", ["Not current", UNOWNED_NOT_CURRENT]],
      ["fresh", ["Current."]],
      ["unknown", ["Not known. Open the source again in a moment."]],
      // A code this dashboard does not know never reads as current.
      ["a_later_code", ["Not known. Open the source again in a moment."]],
    ] as const) {
      vi.mocked(api.inspectKnowledgeSource).mockResolvedValueOnce({ ...crawl, permission_evidence: code });
      collection();
      await screen.findByText("The documents are not available to you.");
      expect(rowLines("Permissions")).toEqual(lines);
      expect(document.body.textContent).not.toContain("a_later_code");
      // No person connected it.
      expect(screen.queryByText("Connected by")).toBeNull();
      cleanup();
    }
    // The same row for a source read with a shared credential.
    vi.mocked(api.inspectKnowledgeSource).mockResolvedValueOnce({
      ...DETAIL,
      access: "mirrored",
      access_rule: CHECKED,
      permission_evidence: "stale",
    });
    collection();
    await screen.findByText("Runbook");
    expect(rowLines("Permissions")).toEqual(["Not current", UNOWNED_NOT_CURRENT]);
  });

  it("an administrator reads who connected a source", async () => {
    const hidden = {
      ...OWNED,
      owned_by_caller: false,
      created_by: "",
      items: [],
      config: {},
      documents: [],
      sync: { ...OWNED.sync, status: "", last_synced_at: "" },
      access_rule: { ...CHECKED, later_matches: null },
      permission_evidence: "",
    };
    vi.mocked(api.inspectKnowledgeSource).mockResolvedValueOnce({ ...hidden, owner_subject: "bob" });
    collection();
    await screen.findByText("The documents are not available to you.");
    expect(screen.getByText("Connected by").nextElementSibling).toHaveTextContent("bob");
    // The owner's state and details stay the owner's.
    expect(rowLines("Permissions")).toEqual(["Shown to the source's owner."]);
    expect(screen.getAllByText("Not available to you")).toHaveLength(3);
    cleanup();
    // A reader who is no administrator is answered no owner, and reads no such row.
    vi.mocked(api.inspectKnowledgeSource).mockResolvedValueOnce({ ...hidden, owner_subject: "" });
    collection();
    await screen.findByText("The documents are not available to you.");
    expect(screen.queryByText("Connected by")).toBeNull();
    cleanup();
    // The owner reads the row too, wherever the answer carries the field.
    vi.mocked(api.inspectKnowledgeSource).mockResolvedValueOnce({ ...OWNED, owner_subject: "alice" });
    collection();
    await screen.findByText("Runbook");
    expect(screen.getByText("Connected by").nextElementSibling).toHaveTextContent("alice");
  });
});

describe("the files a required suite holds", () => {
  const SHA_A = "51".repeat(32);
  const SHA_B = "a7".repeat(32);
  const file = (source_uri: string, content_sha256: string, state = "failed"): HeldDocument => ({
    source_uri,
    suite: "finance",
    revision: 3,
    state,
    passed: 4,
    failed: state === "failed" ? 2 : 0,
    unavailable: 0,
    content_sha256,
  });
  const HEADING = "Held by a required regression suite";
  const open = () =>
    render(<SourceDetailsDialog org="acme" namespace="docs" name="design-docs" noun="namespace" onClose={() => {}} />);
  const answer = (sync: Partial<KnowledgeSourceDetail["sync"]>) =>
    vi.mocked(api.inspectKnowledgeSource).mockResolvedValueOnce({
      ...DETAIL,
      sync: { ...DETAIL.sync, status: "ok", error: "", ...sync },
    });
  afterEach(() => vi.unstubAllGlobals());

  it("the details list each held file and copy its hash", async () => {
    const copied = vi.fn(async (_text: string) => {});
    vi.stubGlobal("navigator", { ...navigator, clipboard: { writeText: copied } });
    // A token narrowed below the namespace is served the second file with no state.
    const narrowed = { ...file("drive/tax.md", SHA_B, ""), passed: null, failed: null, unavailable: null };
    answer({ checks_held: [file("drive/refunds.md", SHA_A), narrowed], checks_held_total: 2 });
    const { baseElement } = open();
    const section = (await screen.findByRole("heading", { name: new RegExp(HEADING) })).closest("section")!;
    expect(section).toHaveTextContent(
      "These files changed at the source and wait for passing results. The stored revision of each stays served.",
    );
    const [first, second] = within(section).getAllByRole("listitem");
    expect(first).toHaveTextContent("drive/refunds.md");
    expect(first).toHaveTextContent("Suite finance, revision 3");
    // The state reads as the Proposals list words it.
    expect(first).toHaveTextContent("2 failed");
    expect(first).toHaveTextContent(SHA_A);
    expect(second).toHaveTextContent("drive/tax.md");
    expect(second).toHaveTextContent(`Suite finance, revision 3${SHA_B}`);
    await userEvent.click(within(second).getByRole("button", { name: "Copy hash of drive/tax.md" }));
    expect(copied).toHaveBeenCalledWith(SHA_B);
    await userEvent.click(within(first).getByRole("button", { name: "Copy hash of drive/refunds.md" }));
    expect(copied).toHaveBeenLastCalledWith(SHA_A);
    expect(section).not.toHaveTextContent("more");
    expect(section).toHaveTextContent(
      "An administrator of the namespace records passing results for a hash from a runner, under the document's address; the next sync writes the file.",
    );
    expect(await axeViolations(baseElement)).toEqual([]);
  });

  it("more held files than listed are counted", async () => {
    answer({ checks_held: [file("drive/refunds.md", SHA_A)], checks_held_total: 23 });
    open();
    const section = (await screen.findByRole("heading", { name: new RegExp(HEADING) })).closest("section")!;
    expect(within(section).getAllByRole("listitem")).toHaveLength(1);
    expect(section).toHaveTextContent("and 22 more");
  });

  it("an assigned source's details list its held documents", async () => {
    // A worker source's sync row and documents are withheld; the held list is drawn from
    // the count the server sent, for a source assigned to a worker subject too.
    const uri = `source-doc:11111111-2222-4333-8444-000000000005:${"c4".repeat(32)}`;
    vi.mocked(api.inspectKnowledgeSource).mockResolvedValueOnce({
      ...DETAIL,
      kind: "mcp",
      credential_mode: "worker",
      worker_subject: "sa:docs-sync",
      managed_by: "sa:host-control",
      created_by: "",
      config: {},
      documents: [],
      sync: { ...DETAIL.sync, status: "ok", error: "", checks_held: [file(uri, SHA_A)], checks_held_total: 3 },
    });
    open();
    const section = (await screen.findByRole("heading", { name: new RegExp(HEADING) })).closest("section")!;
    expect(screen.getByText("A worker source's documents are not shown.")).toBeInTheDocument();
    const [held] = within(section).getAllByRole("listitem");
    expect(held).toHaveTextContent(uri);
    expect(held).toHaveTextContent("Suite finance, revision 3");
    expect(held).toHaveTextContent("2 failed");
    expect(held).toHaveTextContent(SHA_A);
    expect(within(held).getByRole("button", { name: `Copy hash of ${uri}` })).toBeInTheDocument();
    expect(section).toHaveTextContent("and 2 more");
  });

  it("a mirrored source shows no held list", async () => {
    // The server answers a source whose copies are in a mirror no held file.
    answer({ checks_held: [], checks_held_total: 0 });
    open();
    await screen.findByText("Runbook");
    expect(screen.queryByText(HEADING)).toBeNull();
    cleanup();
    // A server a release behind sends neither field.
    answer({});
    open();
    await screen.findByText("Runbook");
    expect(screen.queryByText(HEADING)).toBeNull();
    expect(screen.queryByRole("button", { name: /Copy hash/ })).toBeNull();
  });
});

describe("a held retirement", () => {
  const LINE =
    "12 of 40 documents are no longer listed at the source. Loom kept them, because a listing that drops this many at once is not trusted. They stay searchable until a full sync lists them again or someone accepts the loss.";
  // An assigned source, whose sync block the server answers to every reader of the namespace.
  const answer = (sync: Partial<KnowledgeSourceDetail["sync"]>) =>
    vi.mocked(api.inspectKnowledgeSource).mockResolvedValueOnce({
      ...DETAIL,
      name: "notes",
      kind: "mcp",
      credential_mode: "worker",
      worker_subject: "sa:fleet:scout",
      managed_by: "sa:host-control",
      created_by: "",
      config: {},
      documents: [],
      sync: { ...DETAIL.sync, status: "ok", error: "", ...sync },
    });
  const open = () =>
    render(<SourceDetailsDialog org="acme" namespace="docs" name="notes" noun="namespace" onClose={() => {}} />);

  // Fails when the details of a source that holds a retirement say nothing of it, leave
  // out when its last full listing completed, or put the row before the last sync.
  it("an assigned source's details say a retirement is held and when its last full listing completed", async () => {
    answer({ absent_held: 12, copies: 40, last_full_at: "2026-03-01T12:30:00+00:00" });
    const { baseElement } = open();
    const label = await screen.findByText("Retirement held");
    const row = label.nextElementSibling!;
    expect(row).toHaveTextContent(LINE);
    expect(row).toHaveTextContent("Last full listing");
    expect(row.querySelector("time")).toHaveAttribute("datetime", "2026-03-01T12:30:00.000Z");
    const lastSync = screen.getByText("Last sync");
    expect(lastSync.compareDocumentPosition(label) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(await axeViolations(baseElement)).toEqual([]);
  });

  // Fails when a source that holds nothing, or one a server a release behind answers,
  // shows the row.
  it("a source that holds none shows no row", async () => {
    answer({ absent_held: 0, copies: 0, last_full_at: "2026-03-01T12:30:00+00:00" });
    open();
    await screen.findByText("Last sync");
    expect(screen.queryByText("Retirement held")).toBeNull();
    expect(screen.queryByText(/Last full listing/)).toBeNull();
    cleanup();
    answer({});
    open();
    await screen.findByText("Last sync");
    expect(screen.queryByText("Retirement held")).toBeNull();
  });

  // Fails when the row prints a time, or an empty one, while a full listing has started
  // and not completed.
  it("the row has no time while a full listing is under way", async () => {
    answer({ absent_held: 12, copies: 40, last_full_at: "" });
    open();
    const row = (await screen.findByText("Retirement held")).nextElementSibling!;
    expect(row).toHaveTextContent(LINE);
    expect(row).not.toHaveTextContent("Last full listing");
    expect(row.querySelector("time")).toBeNull();
  });
});
