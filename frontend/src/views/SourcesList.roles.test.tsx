/**
 * Library → Sources by role, over one shared source of each native kind: every role reads
 * the rows; only a caller who administers the namespace (its admin, an org or a platform
 * admin) is offered Add a source, Edit items and Sync now, in the row menu and in the
 * source's details.
 */
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { listQueryHistory } from "../api/queryHistory";
import { resetNamespaceRoleCache } from "../lib/namespaceRole";
import { useStore } from "../lib/state";
import { renderAsRoles, ROLE_NAMESPACE, type TestRole } from "../test/renderAsRoles";
import { cleanup, screen, waitFor, within } from "../test/rtl";
import { Documents } from "./Documents";

const api = vi.hoisted(() => ({
  listKnowledge: vi.fn(async (..._args: unknown[]) => ({ rows: [], next_cursor: null })),
  listCollections: vi.fn(async (): Promise<unknown> => ({ collections: [], next_cursor: null })),
}));
vi.mock("../api", async (load) => ({ ...(await load<typeof import("../api")>()), ...api }));
const sources = vi.hoisted(() => ({ listKnowledgeSources: vi.fn(), inspectKnowledgeSource: vi.fn() }));
vi.mock("../api/knowledgeSources", async (load) => ({
  ...(await load<typeof import("../api/knowledgeSources")>()),
  ...sources,
}));
vi.mock("../api/queryHistory", () => ({
  listQueryHistory: vi.fn(),
  addQueryHistory: vi.fn(),
  removeQueryHistory: vi.fn(),
}));

const SYNC = {
  requested_at: "",
  last_synced_at: "2026-01-01T00:10:00Z",
  status: "ok",
  documents_seen: 4,
  changed: 4,
  removed: 0,
  unconverted: 0,
  unconverted_reasons: {},
  skipped: 0,
  error: "",
};
const ROW = {
  credential_mode: "shared",
  access: "namespace",
  config: {},
  created_by: "ada",
  created_at: "",
  sync: SYNC,
};
/** One shared source of each native kind, as the list answers it. */
const ROWS = [
  {
    ...ROW,
    name: "acme-issues",
    kind: "github",
    items: [{ type: "repository", id: "acme/api", owner: "acme", name: "api" }],
  },
  { ...ROW, name: "acme-wiki", kind: "notion", items: [{ type: "workspace" }] },
  {
    ...ROW,
    name: "acme-chat",
    kind: "slack",
    items: [{ type: "channel", id: "C0123DSGN" }],
    channels: [{ id: "C0123DSGN", name: "design", status: "ok" }],
    backfill_days: 0,
  },
  { ...ROW, name: "acme-tracker", kind: "linear", items: [{ type: "team", id: "eng", include: ["issues"] }] },
];
const KINDS = ["GitHub issues", "Notion", "Slack channels", "Linear"];
/** What a credential field or its hint would say: no role reads any of it on the list. */
const CREDENTIAL_TEXT = /installation id|private key|bot token|api key|client secret|stored encrypted/i;

/** The roles that administer the namespace's sources: its admin, and an org admin, whom
 *  the server admits past their grants. A platform admin is a viewer there. */
const ADMINS: readonly TestRole[] = ["admin", "org_admin"];

/** The Library with its Sources section open, as `?sources=open` keeps it for each role. */
function library() {
  history.replaceState(null, "", "/documents?sources=open");
  return <Documents />;
}

/** Waits for every row of the list. */
async function listed() {
  for (const row of ROWS) await screen.findByRole("button", { name: row.name });
}

beforeEach(() => {
  resetNamespaceRoleCache();
  sources.listKnowledgeSources.mockResolvedValue({ enabled: true, sources: ROWS });
  sources.inspectKnowledgeSource.mockImplementation(async (_place: unknown, name: string) => ({
    ...ROWS.find((row) => row.name === name)!,
    documents: [],
    exclusions: [],
  }));
  vi.mocked(listQueryHistory).mockResolvedValue({ enabled: false, sources: [] });
  useStore.setState({ identity: { org: "dev", namespace: ROLE_NAMESPACE, agent: "loom-ui" }, view: "knowledge" });
});
afterEach(() => {
  history.replaceState(null, "", "/");
  cleanup();
  vi.clearAllMocks();
  useStore.setState({ identity: null, whoami: null, myNamespaces: null });
});

describe("Library → Sources by role", () => {
  // Fails when a role is not shown a row's name, kind or state, or reads a credential.
  it("shows every role each source's name, kind and state, and no credential", async () => {
    await renderAsRoles(library, ["viewer", "writer", "admin", "org_admin", "platform_admin"], async (role) => {
      await listed();
      const list = screen.getByRole("list", { name: /sources/i });
      for (const [i, row] of ROWS.entries()) {
        const item = within(list).getByRole("button", { name: row.name }).closest("li")!;
        expect(item, `${role} ${row.name}`).toHaveTextContent(KINDS[i]!);
        expect(item, `${role} ${row.name}`).toHaveTextContent("Synced");
      }
      expect(list.textContent, role).not.toMatch(CREDENTIAL_TEXT);
    });
  });

  // Fails when a caller who does not administer the namespace is offered Add a source,
  // Edit items or Sync now on a shared source, or its administrator is not.
  it("offers Add a source, Edit items and Sync now to the namespace's administrator alone", async () => {
    await renderAsRoles(library, ["viewer", "writer", "admin", "org_admin", "platform_admin"], async (role) => {
      const admin = ADMINS.includes(role);
      await listed();
      const user = userEvent.setup();
      // Whether another role adds a source with their own account follows their token's
      // claims, which this matrix does not set.
      const add = !!screen.queryByRole("button", { name: "Add a source" });
      if (role === "viewer" || admin) expect(add, role).toBe(admin);
      for (const row of ROWS) {
        const actions = screen.queryByRole("button", { name: `Actions for ${row.name}` });
        if (!admin) {
          expect(actions, `${role} ${row.name}`).toBeNull();
          continue;
        }
        await user.click(actions!);
        const menu = await screen.findByRole("menu");
        expect(within(menu).getByRole("menuitem", { name: "Edit items" }), row.name).toBeInTheDocument();
        expect(within(menu).getByRole("menuitem", { name: "Sync now" }), row.name).toBeInTheDocument();
        await user.keyboard("{Escape}");
        await waitFor(() => expect(screen.queryByRole("menu")).toBeNull());
      }
      await user.click(screen.getByRole("button", { name: "acme-tracker" }));
      const dialog = await screen.findByRole("dialog", { name: "acme-tracker" });
      await within(dialog).findByText("Last sync");
      expect(!!within(dialog).queryByRole("button", { name: "Edit items and options" }), role).toBe(admin);
      expect(!!within(dialog).queryByRole("button", { name: "Sync now" }), role).toBe(admin);
    });
  });
});

describe("Library → Sources: a Drive source's terms attestation", () => {
  const drive = {
    ...ROW,
    name: "acme-decks",
    kind: "gdrive",
    items: [{ type: "folder", id: "f1" }],
    kind_options: { rolling_days: 20 },
    terms_attested_at: "",
  };

  // Fails when the control is offered to a namespace or platform admin, whose call the
  // server refuses, or not to an org admin; or when the details do not say the source's
  // terms.
  it("offers Record terms attestation to an org admin alone and says the terms", async () => {
    sources.listKnowledgeSources.mockResolvedValue({ enabled: true, sources: [drive] });
    sources.inspectKnowledgeSource.mockResolvedValue({ ...drive, documents: [], exclusions: [] });
    await renderAsRoles(library, ["admin", "org_admin", "platform_admin"], async (role) => {
      const user = userEvent.setup();
      await screen.findByRole("button", { name: "acme-decks" });
      const actions = screen.queryByRole("button", { name: "Actions for acme-decks" });
      // A platform admin is a viewer of the namespace: the row has no actions for them.
      if (role === "platform_admin") expect(actions, role).toBeNull();
      else {
        await user.click(actions!);
        const menu = await screen.findByRole("menu");
        expect(!!within(menu).queryByRole("menuitem", { name: "Record terms attestation" }), role).toBe(
          role === "org_admin",
        );
        await user.keyboard("{Escape}");
        await waitFor(() => expect(screen.queryByRole("menu")).toBeNull());
      }
      await user.click(screen.getByRole("button", { name: "acme-decks" }));
      const dialog = await screen.findByRole("dialog", { name: "acme-decks" });
      expect(await within(dialog).findByText("Derived copies kept at most 30 days")).toBeInTheDocument();
    });
  });
});
