import { act, cleanup, fireEvent, render, screen, waitFor, within } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { CodeRepoSummary, MyNamespaceEntry, NamespaceInfo, TokenEntry, TokenCreated, WhoAmI } from "../api";
import { ApiError } from "../lib/errors";
import { docsText } from "../lib/docsText";
import { useStore } from "../lib/state";
import { resetNamespaceRoleCache } from "../lib/namespaceRole";
import { invalidateShared } from "../lib/sharedReads";
import { Setup } from "./Setup";
import { QuickConnect } from "./Tokens";
import { codexToolTables } from "../lib/clients";
import { axeViolations } from "../test/axe";

// One token form: what it reads (everything you belong to, or only the ticked
// namespaces), where it saves, a name and an expiry; one result dialog for every tool.

const created = (over: Partial<TokenCreated> = {}): TokenCreated => ({
  token: "tok-1",
  name: "token-2026-01-01-abcdef",
  sa_subject: "sa:token-2026-01-01-abcdef-123456",
  org: "dev",
  namespaces: ["ns-a", "*"],
  ns_roles: {},
  roles: ["writer"],
  reads_everything: true,
  saves_to: "ns-a",
  created_at: "2026-01-01T00:00:00",
  expires_at: null,
  mcp_url: "http://loom.test/mcp",
  ...over,
});

vi.mock("../components/Toast", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../components/Toast")>()),
  toast: vi.fn(),
  toastError: vi.fn(),
}));
vi.mock("../api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../api")>();
  return {
    ...actual,
    post: vi.fn(),
    listTokens: vi.fn(async (): Promise<TokenEntry[]> => []),
    listMine: vi.fn(async () => []),
    listCodeRepos: vi.fn(async (): Promise<CodeRepoSummary[]> => []),
    listBlacklist: vi.fn(async () => ({ rows: [] })),
    createToken: vi.fn(async () => created()),
    isAuthDisabled: vi.fn(() => false),
    storedToken: vi.fn(() => null),
    // The create step reads the name first: no namespace is stored under it.
    getNamespace: vi.fn(async (): Promise<NamespaceInfo | null> => null),
    registerNamespace: vi.fn(async () => ({ registered: true })),
    listCollections: vi.fn(async () => ({ collections: [], next_cursor: null })),
  };
});
import {
  createToken,
  post,
  getNamespace,
  isAuthDisabled,
  listCodeRepos,
  listCollections,
  listMine,
  listTokens,
  registerNamespace,
  storedToken,
} from "../api";
import { heldRole } from "../lib/role";
import { toast, toastError } from "../components/Toast";

const ORG = "dev";
function row(namespace: string, over: Partial<MyNamespaceEntry> = {}): MyNamespaceEntry {
  return {
    namespace,
    role: "admin",
    status: "active",
    visibility: "private",
    description: "",
    joined_at: null,
    is_new: false,
    kind: "memory",
    ...over,
  };
}
const rolesRead = (...rows: MyNamespaceEntry[]) => Object.assign(rows, { token_roles_read: true });
const ROWS = [
  row("ns-a"),
  row("ns-b", { role: "writer" }),
  row("ns-c", { role: "viewer" }),
  row("code-x", { role: "viewer", kind: "code" }),
  row("code-secret", { role: "viewer", kind: "code" }),
];
const REPOS = [
  { namespace: "code-x", repo: "org/x", branch: "main", classification: "standard" },
  { namespace: "code-secret", repo: "org/secret", branch: "main", classification: "restricted" },
] as unknown as CodeRepoSummary[];
const admin: WhoAmI = { authenticated: true, subject: "a@x", org: ORG, roles: ["ADMIN"] };
const WAIT = { timeout: 5000 };
/** The namespace stored under `namespace`, as the create step's read of the name answers it. */
const storedNs = (namespace: string, over: Partial<NamespaceInfo> = {}): NamespaceInfo => ({
  namespace,
  owner_email: "a@x",
  description: "kept",
  tags: [],
  active: true,
  consolidation_enabled: false,
  conflict_threshold: null,
  created_at: "",
  updated_at: "",
  ...over,
});
/** Opens "Only what you choose", types `name` as a namespace of its own and presses Create namespace. */
const createNamespaceNamed = async (name: string) => {
  await userEvent.click(await screen.findByRole("radio", { name: "Only what you choose" }, WAIT));
  await screen.findByRole("checkbox", { name: "Read ns-a" }, WAIT);
  await userEvent.type(screen.getByLabelText("New namespace name"), name);
  await userEvent.click(screen.getByRole("button", { name: "Create namespace" }));
};

const switchTo = (namespace: string) =>
  act(() => {
    useStore.setState({ identity: { org: ORG, namespace, agent: "loom-ui" } });
  });
const savesTo = () => screen.getByLabelText(/Saves memories to/);
const CREDENTIAL_TYPES = ["My coding agent (acts as you)", "Standard token", "Claude Code capture", "Codex capture"];
const typePicked = () =>
  CREDENTIAL_TYPES.some((name) => screen.queryByRole("radio", { name })?.getAttribute("aria-checked") === "true");
const create = async () => {
  // The Tokens page preselects no credential type for a signed-in person: a case about
  // something else makes a Standard token.
  if (!typePicked()) await userEvent.click(screen.getByRole("radio", { name: "Standard token" }));
  await userEvent.click(screen.getByRole("button", { name: /Create token/ }));
  await waitFor(() => expect(createToken).toHaveBeenCalledTimes(1), WAIT);
  return vi.mocked(createToken).mock.calls[0][0];
};
// Click UI's Select opens its options in a popover dialog, the last one open.
const openOptions = async (label: RegExp) => {
  await userEvent.click(screen.getByLabelText(label));
  return (await screen.findAllByRole("dialog", undefined, WAIT)).at(-1) as HTMLElement;
};
const pickOption = async (label: RegExp, option: RegExp) => {
  await userEvent.click(await within(await openOptions(label)).findByText(option, undefined, WAIT));
};
const TOOLSET_KEY = "loom_last_mcp_toolset_v1";
const TOOLSETS = [
  "Client default",
  "Case lookup (recall)",
  "Read only (context)",
  "Memory and read (core+context)",
  "Coding and read (coding+context)",
];
const pickToolset = (name: string) => userEvent.click(screen.getByRole("radio", { name }));
/** The `claude mcp add` line of the created dialog's Claude Code setup. */
const mcpAdd = () => screen.getByText(/^claude mcp add /).textContent;
/** The `server_url` the Claude Code plugin step installs with. */
const pluginUrl = () => /server_url=(\S+)"/.exec(screen.getByTestId("claude-code-recommended").textContent ?? "")?.[1];

describe("the token form", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    localStorage.clear();
    window.history.replaceState(null, "", "/settings");
    resetNamespaceRoleCache();
    // Each case answers list_mine and code.repos its own way.
    invalidateShared();
    vi.mocked(listMine).mockResolvedValue(ROWS);
    vi.mocked(isAuthDisabled).mockReturnValue(false);
    vi.mocked(storedToken).mockReturnValue(null);
    vi.mocked(listCodeRepos).mockResolvedValue(REPOS);
    vi.mocked(listCollections).mockResolvedValue({ collections: [], next_cursor: null });
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => new Response("{}", { status: 200 })),
    );
    useStore.setState({
      authed: true,
      whoami: admin,
      myNamespaces: ROWS,
      identity: { org: ORG, namespace: "ns-a", agent: "loom-ui" },
      view: "setup",
      memoriesVersion: 0,
      paletteRequest: null,
      paletteOpens: 0,
    });
  });
  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
    useStore.setState({ whoami: null, myNamespaces: null, identity: null });
  });

  it("points a person to an invitation, not a token", async () => {
    render(<Setup />);
    await userEvent.click(await screen.findByRole("button", { name: "invite them to a namespace" }, WAIT));
    expect(useStore.getState().view).toBe("browse");
  });

  it("with sign-in off, says nothing of inviting a person", async () => {
    vi.mocked(isAuthDisabled).mockReturnValue(true);
    render(<Setup />);
    await screen.findByText(/A token lets an AI tool, agent or script use Loom as you/, undefined, WAIT);
    expect(screen.queryByRole("button", { name: "invite them to a namespace" })).toBeNull();
  });

  it("by default reads everything and saves to the page's namespace, with no name", async () => {
    render(<Setup />);
    await waitFor(() => expect(savesTo()).toHaveTextContent(/^ns-a/), WAIT);
    expect(screen.getByRole("radio", { name: "Everything you belong to" })).toBeChecked();
    expect(await create()).toEqual({ name: undefined, namespaces: ["ns-a", "*"], ttl_days: 90 });
  });

  it("capture credentials only allow a named namespace", async () => {
    render(<Setup />);
    await userEvent.click(await screen.findByRole("radio", { name: "Claude Code capture" }, WAIT));
    expect(screen.queryByRole("radio", { name: "Everything you belong to" })).not.toBeInTheDocument();
    expect(screen.getByRole("radio", { name: "Only what you choose" })).toBeChecked();
    await userEvent.click(await screen.findByRole("checkbox", { name: "Read ns-a" }, WAIT));
    expect(screen.getByText("Writer", { exact: true })).toBeVisible();
    expect(screen.queryByRole("combobox", { name: "Role on ns-a" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Create namespace" })).not.toBeInTheDocument();
    const request = await create();
    expect(request.namespaces).toEqual([{ namespace: "ns-a", role: "writer" }]);
    expect(request).toMatchObject({ capture_origin: "claude-code" });
    expect(request.namespaces).not.toContain("*");
  });

  it("clears the old save hint after switching to capture", async () => {
    vi.mocked(registerNamespace).mockResolvedValueOnce({
      registered: true,
      created: true,
      namespace: "weekly-review",
      updated_at: "",
    });
    render(<Setup />);
    await userEvent.click(await screen.findByRole("radio", { name: "Standard token" }, WAIT));
    await userEvent.click(screen.getByRole("radio", { name: "Only what you choose" }));
    await userEvent.click(await screen.findByRole("checkbox", { name: "Read ns-a" }, WAIT));
    await userEvent.click(screen.getByRole("checkbox", { name: "Read ns-b" }));
    await pickOption(/Saves memories to/, /^ns-b$/);
    vi.mocked(listMine).mockResolvedValueOnce([row("ns-a", { role: "writer" }), row("weekly-review")]);
    await createNamespaceNamed("weekly-review");
    const old = "Saves to ns-a now: ns-b is no longer ticked.";
    expect(await screen.findByText(old, undefined, WAIT)).toHaveAttribute("aria-live", "polite");
    await userEvent.click(screen.getByRole("radio", { name: "Codex capture" }));
    expect(savesTo()).toHaveTextContent("weekly-review");
    expect(savesTo()).not.toHaveAccessibleDescription(old);
    expect(screen.queryByText(old)).toBeNull();
    expect(await create()).toMatchObject({
      namespaces: [{ namespace: "weekly-review", role: "writer" }],
      saves_to: "weekly-review",
      capture_origin: "codex",
    });
  });

  describe("a delegated standard token", () => {
    const team = row("team", { role: "jwt", token_role: "viewer" });
    beforeEach(() => {
      useStore.setState({
        whoami: { ...admin, subject: "sa:review", is_service_account: true, delegated: true, namespaces: ["team"] },
        myNamespaces: [team],
      });
      vi.mocked(listMine).mockResolvedValue(rolesRead(team));
    });

    it.each([false, undefined])(
      "blocks Everything on an unread role list (%s) until a retry",
      async (token_roles_read) => {
        vi.mocked(listMine).mockResolvedValueOnce(Object.assign([{ ...team, token_role: null }], { token_roles_read }));
        render(<Setup />);
        const button = await screen.findByRole("button", { name: /Create token/ }, WAIT);
        await waitFor(() => expect(listMine).toHaveBeenCalledTimes(1), WAIT);
        expect(button).toBeDisabled();
        expect(screen.queryByTestId("token-read-scope")).toBeNull();
        await userEvent.click(screen.getByRole("button", { name: "Retry loading namespaces" }));
        await waitFor(() => expect(button).toBeEnabled(), WAIT);
        expect(listMine).toHaveBeenCalledTimes(2);
        expect(screen.getByTestId("token-read-scope")).toHaveTextContent("team");
        expect((await create()).namespaces).toEqual(["*"]);
      },
    );

    it("keeps the listed choice and lower role across an unread role list", async () => {
      const direct = row("ns-a", { token_role: "admin" });
      const adminTeam = { ...team, token_role: "admin" as const };
      const granted = rolesRead(direct, adminTeam, row("weekly-review", { token_role: "admin" }));
      vi.mocked(listMine)
        .mockResolvedValueOnce(rolesRead(direct, adminTeam))
        .mockResolvedValueOnce(
          Object.assign(
            granted.map((r) => ({ ...r, token_role: null })),
            { token_roles_read: false },
          ),
        )
        .mockResolvedValueOnce(granted);
      vi.mocked(registerNamespace).mockResolvedValueOnce({
        registered: true,
        created: true,
        namespace: "weekly-review",
        updated_at: "",
      });
      render(<Setup />);
      await userEvent.click(await screen.findByRole("radio", { name: "Only what you choose" }, WAIT));
      await userEvent.click(await screen.findByRole("checkbox", { name: "Read team" }, WAIT));
      await pickOption(/Role on team/i, /^Writer$/);
      await createNamespaceNamed("weekly-review");
      await userEvent.click(await screen.findByRole("button", { name: "Retry loading namespaces" }, WAIT));
      expect(await screen.findByRole("checkbox", { name: "Read weekly-review" }, WAIT)).toBeChecked();
      expect(registerNamespace).toHaveBeenCalledTimes(1);
      expect(await create()).toMatchObject({
        namespaces: [
          { namespace: "team", role: "writer" },
          { namespace: "weekly-review", role: "admin" },
        ],
        saves_to: "team",
      });
    });

    it.each(["everything", "listed"])("uses the mixed parent roles for %s", async (reach) => {
      const direct = { ...team, namespace: "notes", token_role: "writer" as const };
      useStore.setState({
        whoami: {
          ...admin,
          subject: "sa:review",
          delegated: true,
          is_service_account: true,
          roles: [],
          namespaces: ["notes", "team"],
          ns_roles: { notes: "writer", team: "viewer" },
        },
      });
      vi.mocked(listMine).mockResolvedValue(rolesRead(direct, team));
      render(<Setup />);
      const scope = await screen.findByTestId("token-read-scope", undefined, WAIT);
      expect(await within(scope).findByText("notes", undefined, WAIT)).toBeVisible();
      if (reach === "everything") {
        expect(screen.getByTestId("token-saves-nowhere")).toHaveTextContent("only reads");
        expect((await create()).namespaces).toEqual(["*"]);
      } else {
        await userEvent.click(screen.getByRole("radio", { name: "Only what you choose" }));
        await userEvent.click(screen.getByRole("checkbox", { name: "Read notes" }));
        expect(await create()).toMatchObject({
          namespaces: [{ namespace: "notes", role: "writer" }],
          saves_to: "notes",
        });
      }
    });

    it.each([true, false])("uses the collection ceiling only with verified access (%s)", async (verified) => {
      const notes = { ...team, namespace: "notes", token_role: "writer" as const };
      const collection = row("col-a", { role: "jwt", kind: "collection", token_role: verified ? "viewer" : null });
      useStore.setState({
        whoami: {
          ...admin,
          subject: "sa:review",
          delegated: true,
          is_service_account: true,
          roles: [],
          namespaces: ["notes", "col-a"],
          ns_roles: { notes: "writer", "col-a": "viewer" },
        },
      });
      vi.mocked(listMine).mockResolvedValue(rolesRead(notes, collection));
      render(<Setup />);
      const scope = await screen.findByTestId("token-read-scope", undefined, WAIT);
      expect(await within(scope).findByText("notes", undefined, WAIT)).toBeVisible();
      expect(scope).not.toHaveTextContent("any you join later");
      expect(within(scope).queryByText("col-a") !== null).toBe(verified);
      if (verified) expect(screen.getByTestId("token-saves-nowhere")).toHaveTextContent("only reads");
      else expect(savesTo()).toHaveTextContent("notes");
      expect((await create()).namespaces).toEqual(verified ? ["*"] : ["notes", "*"]);
    });

    it("shows where the new token writes after retry on an unread inherited role", async () => {
      const unread = Object.assign([{ ...team, token_role: null }], { token_roles_read: false });
      const writer = rolesRead({ ...team, token_role: "writer" });
      useStore.setState({
        whoami: {
          ...admin,
          subject: "sa:review",
          is_service_account: true,
          delegated: true,
          roles: ["writer"],
          namespaces: ["*"],
        },
        myNamespaces: unread,
      });
      vi.mocked(listMine).mockResolvedValueOnce(unread).mockResolvedValueOnce(writer);
      vi.mocked(createToken).mockResolvedValueOnce(
        created({
          reads_everything: false,
          namespaces: ["team"],
          ns_roles: { team: "writer" },
          roles: [],
          saves_to: "team",
        }),
      );
      render(<Setup />);
      await userEvent.click(await screen.findByRole("button", { name: "Retry loading namespaces" }, WAIT));
      await userEvent.click(screen.getByRole("radio", { name: "Only what you choose" }));
      await userEvent.click(await screen.findByRole("checkbox", { name: "Read team" }, WAIT));
      expect(await create()).toMatchObject({ namespaces: [{ namespace: "team", role: "writer" }], saves_to: "team" });
      expect(await screen.findByTestId("minted-token-scope", undefined, WAIT)).toHaveTextContent("Saves to team.");
      expect(useStore.getState().myNamespaces?.[0].token_role).toBe("writer");
    });

    it("includes the named grant in Everything", async () => {
      render(<Setup />);
      const scope = await screen.findByTestId("token-read-scope", undefined, WAIT);
      expect(await within(scope).findByText("team", undefined, WAIT)).toBeVisible();
      expect((await create()).namespaces).toEqual(["*"]);
    });

    it("offers the verified role in a list and skips unverified names", async () => {
      vi.mocked(listMine).mockResolvedValue(
        rolesRead(team, row("unknown", { role: "jwt" }), row("none", { role: "jwt", token_role: null })),
      );
      render(<Setup />);
      await userEvent.click(await screen.findByRole("radio", { name: "Only what you choose" }, WAIT));
      await userEvent.click(await screen.findByRole("checkbox", { name: "Read team" }, WAIT));
      expect(screen.queryByRole("checkbox", { name: /Read (unknown|none)/ })).toBeNull();
      expect((await create()).namespaces).toEqual([{ namespace: "team", role: "viewer" }]);
    });

    it("limits the creator's grant to the verified role", async () => {
      vi.mocked(listMine).mockResolvedValue(rolesRead(row("team", { inherited: true, token_role: "viewer" })));
      render(<Setup />);
      await userEvent.click(await screen.findByRole("radio", { name: "Only what you choose" }, WAIT));
      await userEvent.click(await screen.findByRole("checkbox", { name: "Read team" }, WAIT));
      const request = await create();
      expect(request.namespaces).toEqual([{ namespace: "team", role: "viewer" }]);
      expect(request.saves_to).toBeUndefined();
    });

    it("keeps a named choice at the new lower role after a refresh", async () => {
      const direct = row("ns-a", { token_role: "admin" });
      vi.mocked(listMine)
        .mockResolvedValueOnce(rolesRead(direct, { ...team, token_role: "writer" }))
        .mockResolvedValueOnce(rolesRead(direct, team, row("weekly-review", { token_role: "admin" })));
      render(<Setup />);
      await userEvent.click(await screen.findByRole("radio", { name: "Only what you choose" }, WAIT));
      await userEvent.click(await screen.findByRole("checkbox", { name: "Read team" }, WAIT));
      await createNamespaceNamed("weekly-review");
      expect(await screen.findByRole("checkbox", { name: "Read weekly-review" }, WAIT)).toBeChecked();
      expect(await create()).toMatchObject({
        namespaces: [
          { namespace: "team", role: "viewer" },
          { namespace: "weekly-review", role: "admin" },
        ],
        saves_to: "weekly-review",
      });
    });

    it("requires a direct grant for capture even when the token can administer a name", async () => {
      vi.mocked(listMine).mockResolvedValue(
        rolesRead(
          { ...team, token_role: "admin" },
          row("from-creator", { inherited: true, token_role: "admin" }),
          row("direct", { token_role: "admin" }),
        ),
      );
      render(<Setup />);
      await userEvent.click(await screen.findByRole("radio", { name: "Only what you choose" }, WAIT));
      await userEvent.click(await screen.findByRole("checkbox", { name: "Read team" }, WAIT));
      await userEvent.click(screen.getByRole("radio", { name: "Codex capture" }));
      expect(screen.queryByRole("checkbox", { name: /Read (team|from-creator)/ })).toBeNull();
      await userEvent.click(screen.getByRole("checkbox", { name: "Read direct" }));
      expect(await create()).toMatchObject({
        namespaces: [{ namespace: "direct", role: "writer" }],
        saves_to: "direct",
        capture_origin: "codex",
      });
    });

    it("does not complete registration on a named role without its own grant", async () => {
      const direct = row("ns-a", { token_role: "admin" });
      vi.mocked(registerNamespace).mockResolvedValueOnce({
        registered: true,
        created: true,
        namespace: "weekly-review",
        updated_at: "",
      });
      vi.mocked(listMine)
        .mockResolvedValueOnce(rolesRead(direct))
        .mockResolvedValue(rolesRead(direct, row("weekly-review", { role: "jwt", token_role: "admin" })));
      render(<Setup />);
      await createNamespaceNamed("weekly-review");
      await userEvent.click(await screen.findByRole("button", { name: "Stop waiting" }, WAIT));
      expect(await screen.findByRole("checkbox", { name: "Read weekly-review" }, WAIT)).not.toBeChecked();
      expect(createToken).not.toHaveBeenCalled();
    });
  });

  it("keeps claim-only names out of the everything summary without dropping pending joins", async () => {
    vi.mocked(listMine).mockResolvedValue([
      row("ns-a"),
      row("pending-team", { status: "pending" }),
      row("token-only", { role: "jwt", token_role: "admin" }),
      row("claim-repo", { kind: "code", role: "jwt", token_role: "viewer" }),
    ]);
    render(<Setup />);
    const scope = await screen.findByTestId("token-read-scope", undefined, WAIT);
    expect(await within(scope).findByText("ns-a", undefined, WAIT)).toBeVisible();
    expect(scope).not.toHaveTextContent("token-only");
    expect(scope).not.toHaveTextContent("claim-repo");
    expect(scope).toHaveTextContent("Awaiting approval: pending-team.");
    expect((await create()).namespaces).toEqual(["ns-a", "*"]);
  });

  it("uses the grant when the optional status is absent during a refresh", async () => {
    vi.mocked(registerNamespace).mockResolvedValueOnce({
      registered: true,
      created: true,
      namespace: "weekly-review",
      updated_at: "",
    });
    render(<Setup />);
    await userEvent.click(await screen.findByRole("radio", { name: "Standard token" }, WAIT));
    vi.mocked(listMine).mockResolvedValueOnce([...ROWS, row("weekly-review", { status: undefined })]);
    await createNamespaceNamed("weekly-review");
    await waitFor(() => expect(listMine).toHaveBeenCalledTimes(2), WAIT);
    expect(screen.queryByRole("button", { name: "Retry loading namespaces" })).toBeNull();
    await userEvent.click(screen.getByRole("radio", { name: "Codex capture" }));
    expect(screen.getByRole("checkbox", { name: "Read weekly-review" })).toBeChecked();
    expect(await create()).toMatchObject({
      namespaces: [{ namespace: "weekly-review", role: "writer" }],
      saves_to: "weekly-review",
      capture_origin: "codex",
    });
  });

  it("a namespace still awaiting approval is named as readable once approved", async () => {
    vi.mocked(listMine).mockResolvedValue([...ROWS, row("ns-asked", { status: "pending" })]);
    render(<Setup />);
    expect(await screen.findByText(/Awaiting approval: ns-asked\./, undefined, WAIT)).toBeInTheDocument();
  });

  it("saves to where the page goes, unless a namespace was picked here", async () => {
    render(<Setup />);
    await waitFor(() => expect(savesTo()).toHaveTextContent(/^ns-a/), WAIT);
    switchTo("ns-b");
    await waitFor(() => expect(savesTo()).toHaveTextContent(/^ns-b/), WAIT);
    await pickOption(/Saves memories to/, /^ns-a$/);
    switchTo("ns-b");
    expect(savesTo()).toHaveTextContent(/^ns-a/);
    // A namespace you only read is not offered as where it saves.
    const options = await openOptions(/Saves memories to/);
    expect(within(options).getByText("ns-b")).toBeInTheDocument();
    expect(within(options).queryByText("ns-c")).not.toBeInTheDocument();
  });

  it("a ticked restricted repository is named beside `*`, with the name typed", async () => {
    render(<Setup />);
    await userEvent.click(await screen.findByRole("checkbox", { name: "Also read org/secret" }, WAIT));
    await userEvent.type(screen.getByLabelText("Name"), "laptop");
    expect(await create()).toMatchObject({ name: "laptop", namespaces: ["ns-a", "*", "code-secret"] });
  });

  it("only what you choose: the ticked list in search order with a role each", async () => {
    render(<Setup />);
    await userEvent.click(await screen.findByRole("radio", { name: "Only what you choose" }, WAIT));
    await userEvent.click(await screen.findByRole("checkbox", { name: "Read ns-a" }, WAIT));
    await userEvent.click(screen.getByRole("checkbox", { name: "Read ns-c" }));
    await userEvent.click(screen.getByRole("checkbox", { name: "Read ns-b" }));
    await userEvent.click(screen.getByRole("checkbox", { name: "Read org/x branch main" }));
    // It saves to the first ticked namespace it writes, recorded in the token.
    expect(savesTo()).toHaveTextContent(/^ns-a/);
    const sent = await create();
    expect(sent.saves_to).toBe("ns-a");
    expect(sent.namespaces).toEqual([
      { namespace: "ns-a", role: "admin" },
      { namespace: "ns-c", role: "viewer" },
      { namespace: "ns-b", role: "writer" },
      { namespace: "code-x", role: "viewer" },
    ]);
  });

  it("a restricted repository is picked by repository and branch beside the ticked namespaces", async () => {
    // Two memory namespaces and a restricted repository with a release branch, held as
    // admin, viewer and viewer: the mint a CI token for one team and its private code needs.
    const owner = [
      row("team-private"),
      row("team-public", { role: "viewer" }),
      row("code-acme-private-26-8", { role: "viewer", kind: "code" }),
      row("code-acme-private", { role: "viewer", kind: "code" }),
    ];
    const repos = [
      {
        namespace: "code-acme-private",
        repo: "acme/private",
        branch: "master",
        classification: "restricted",
      },
      {
        namespace: "code-acme-private-26-8",
        repo: "acme/private",
        branch: "26.8",
        classification: "restricted",
      },
    ] as unknown as CodeRepoSummary[];
    vi.mocked(listMine).mockResolvedValue(owner);
    vi.mocked(listCodeRepos).mockResolvedValue(repos);
    useStore.setState({ myNamespaces: owner, identity: { org: ORG, namespace: "team-private", agent: "loom-ui" } });
    render(<Setup />);
    await userEvent.click(await screen.findByRole("radio", { name: "Only what you choose" }, WAIT));
    // The repository by its name, its branches beneath it, marked restricted; never its
    // namespace identifier among the memory namespaces.
    const repo = await screen.findByRole("checkbox", { name: "Read every branch of acme/private" }, WAIT);
    expect(repo.closest("div")?.parentElement).toHaveTextContent("restricted");
    // The default branch first, as the repository lists it, whatever order the grants came in.
    const branches = screen.getAllByRole("checkbox", { name: /^Read acme\/private branch / });
    expect(branches.map((b) => b.getAttribute("aria-label"))).toEqual([
      "Read acme/private branch master",
      "Read acme/private branch 26.8",
    ]);
    expect(screen.queryByRole("checkbox", { name: "Read code-acme-private" })).not.toBeInTheDocument();
    await userEvent.click(screen.getByRole("checkbox", { name: "Read team-private" }));
    await userEvent.click(screen.getByRole("checkbox", { name: "Read team-public" }));
    await userEvent.click(screen.getByRole("checkbox", { name: "Read acme/private branch master" }));
    expect((await create()).namespaces).toEqual([
      { namespace: "team-private", role: "admin" },
      { namespace: "team-public", role: "viewer" },
      { namespace: "code-acme-private", role: "viewer" },
    ]);
  }, 20_000);

  it("only what you choose: nothing is ticked at first, the page's namespace and the personal one included", async () => {
    const mine = [row("personal-a"), ...ROWS];
    vi.mocked(listMine).mockResolvedValue(mine);
    useStore.setState({ myNamespaces: mine, identity: { org: ORG, namespace: "ns-b", agent: "loom-ui" } });
    render(<Setup />);
    await userEvent.click(await screen.findByRole("radio", { name: "Only what you choose" }, WAIT));
    const personal = await screen.findByRole("checkbox", { name: "Read personal-a" }, WAIT);
    expect(personal).not.toBeChecked();
    for (const ns of ["ns-a", "ns-b", "ns-c"]) {
      expect(screen.getByRole("checkbox", { name: `Read ${ns}` })).not.toBeChecked();
    }
    expect(screen.queryByRole("list", { name: "Search order" })).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: /Create token/ })).toBeDisabled();
    expect(screen.getByText(/Tick what this token reads/)).toBeInTheDocument();
  });

  it("only what you choose: each row shows your role, and the ordered list offers roles up to it", async () => {
    render(<Setup />);
    await userEvent.click(await screen.findByRole("radio", { name: "Only what you choose" }, WAIT));
    await screen.findByRole("checkbox", { name: "Read ns-b" }, WAIT);
    const name = screen.getAllByText("ns-b").find((el) => el.tagName === "SPAN") as HTMLElement;
    expect(name.parentElement).toHaveTextContent("Your role: Writer");
    await userEvent.click(screen.getByRole("checkbox", { name: "Read ns-b" }));
    const options = await openOptions(/^Role on ns-b$/);
    expect(within(options).getByText("Writer")).toBeInTheDocument();
    expect(within(options).getByText("Viewer")).toBeInTheDocument();
    expect(within(options).queryByText("Admin")).not.toBeInTheDocument();
  });

  it("only what you choose: one ticked namespace offers nothing to reorder", async () => {
    render(<Setup />);
    await userEvent.click(await screen.findByRole("radio", { name: "Only what you choose" }, WAIT));
    await userEvent.click(await screen.findByRole("checkbox", { name: "Read ns-a" }, WAIT));
    const order = screen.getByRole("list", { name: "Search order" });
    expect(order.querySelector("[draggable]")).toBeNull();
    expect(screen.queryByText(/to change the order/)).toBeNull();
    expect(screen.queryByText(/Number 1 is searched first/)).toBeNull();
    await userEvent.click(screen.getByRole("checkbox", { name: "Read ns-b" }));
    expect(screen.getByText(/to change the order/)).toBeInTheDocument();
    // The reorder hint is the list's description, so a screen reader hears it on the list.
    expect(order).toHaveAccessibleDescription(/^Number 1 is searched first\. Drag a row by its grip/);
  });

  it("only what you choose: every tick can be taken back, and then nothing is created", async () => {
    render(<Setup />);
    await userEvent.click(await screen.findByRole("radio", { name: "Only what you choose" }, WAIT));
    await userEvent.click(await screen.findByRole("checkbox", { name: "Read ns-a" }, WAIT));
    await userEvent.click(screen.getByRole("checkbox", { name: "Read ns-b" }));
    await userEvent.click(screen.getByRole("checkbox", { name: "Read ns-a" }));
    await userEvent.click(screen.getByRole("checkbox", { name: "Read ns-b" }));
    expect(screen.queryByRole("list", { name: "Search order" })).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: /Create token/ })).toBeDisabled();
  });

  it("only what you choose: the arrows reorder the list, and the token carries the order shown", async () => {
    render(<Setup />);
    await userEvent.click(await screen.findByRole("radio", { name: "Only what you choose" }, WAIT));
    for (const ns of ["ns-a", "ns-b", "ns-c"]) {
      await userEvent.click(await screen.findByRole("checkbox", { name: `Read ${ns}` }, WAIT));
    }
    const order = () =>
      within(screen.getByRole("list", { name: "Search order" }))
        .getAllByRole("listitem")
        .map((li) => li.textContent?.match(/ns-[abc]/)?.[0]);
    expect(order()).toEqual(["ns-a", "ns-b", "ns-c"]);
    // The first row cannot go up, the last cannot go down.
    expect(screen.getByRole("button", { name: "Move ns-a up" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Move ns-c down" })).toBeDisabled();
    const up = screen.getByRole("button", { name: "Move ns-c up" });
    await userEvent.click(up);
    expect(order()).toEqual(["ns-a", "ns-c", "ns-b"]);
    expect(up).toHaveFocus();
    await userEvent.click(up);
    expect(order()).toEqual(["ns-c", "ns-a", "ns-b"]);
    // At the top its Move up is gone; focus moves to its Move down, not to the page.
    expect(screen.getByRole("button", { name: "Move ns-c down" })).toHaveFocus();
    expect(screen.getByRole("status")).toHaveTextContent("ns-c moved to 1 of 3");
    const down = screen.getByRole("button", { name: "Move ns-c down" });
    await userEvent.click(down);
    // A row moved down is re-inserted: focus still lands back on the arrow pressed.
    expect(screen.getByRole("button", { name: "Move ns-c down" })).toHaveFocus();
    // And at the bottom its Move down is gone; focus moves to its Move up.
    await userEvent.click(down);
    expect(order()).toEqual(["ns-a", "ns-b", "ns-c"]);
    expect(screen.getByRole("button", { name: "Move ns-c up" })).toHaveFocus();
    expect(screen.getByRole("status")).toHaveTextContent("ns-c moved to 3 of 3");
    // A tick empties the line, so a later move with the same words is announced again.
    await userEvent.click(screen.getByRole("checkbox", { name: "Read ns-b" }));
    expect(screen.getByRole("status")).toHaveTextContent("");
    await userEvent.click(screen.getByRole("checkbox", { name: "Read ns-b" }));
    await userEvent.click(screen.getByRole("button", { name: "Move ns-c up" }));
    expect(screen.getByRole("status")).toHaveTextContent("ns-c moved to 1 of 3");
    expect((await create()).namespaces.map((n) => (typeof n === "string" ? n : n.namespace))).toEqual([
      "ns-c",
      "ns-a",
      "ns-b",
    ]);
  });

  it("only what you choose: a role is picked in the ordered list and sent with the namespace", async () => {
    render(<Setup />);
    await userEvent.click(await screen.findByRole("radio", { name: "Only what you choose" }, WAIT));
    await userEvent.click(await screen.findByRole("checkbox", { name: "Read ns-a" }, WAIT));
    await pickOption(/^Role on ns-a$/, /^Viewer$/);
    expect((await create()).namespaces).toEqual([{ namespace: "ns-a", role: "viewer" }]);
  });

  it("the result of a list token names its namespaces in the order they are searched", async () => {
    vi.mocked(createToken).mockResolvedValueOnce(
      created({
        namespaces: ["ns-c", "ns-a"],
        ns_roles: { "ns-c": "viewer", "ns-a": "admin" },
        reads_everything: false,
        saves_to: "ns-a",
      }),
    );
    render(<Setup />);
    await userEvent.click(await screen.findByRole("radio", { name: "Only what you choose" }, WAIT));
    await userEvent.click(await screen.findByRole("checkbox", { name: "Read ns-c" }, WAIT));
    await userEvent.click(screen.getByRole("checkbox", { name: "Read ns-a" }));
    await create();
    expect(await screen.findByTestId("minted-token-scope", undefined, WAIT)).toHaveTextContent(
      "Reads only these, searched in this order: 1. ns-c, 2. ns-a. Saves to ns-a.",
    );
  });

  it("keeps an earlier denial when a namespace creation refresh has no token roles", async () => {
    const jwt = row("sealed", { role: "jwt" });
    useStore.setState({
      whoami: { ...admin, roles: ["ORG_ADMIN"], namespaces: ["sealed"], reads_org: true },
      myNamespaces: Object.assign([...ROWS, jwt], { token_roles_read: true }),
    });
    vi.mocked(listMine).mockResolvedValue(
      Object.assign([...ROWS, jwt, row("nightly-bot")], { token_roles_read: false }),
    );
    render(<Setup />);
    await createNamespaceNamed("nightly-bot");
    await waitFor(
      () => expect(useStore.getState().myNamespaces?.some((m) => m.namespace === "nightly-bot")).toBe(true),
      WAIT,
    );
    const s = useStore.getState();
    expect(heldRole(s.whoami!, s.myNamespaces, "sealed")).toBe("none");
  });

  it("only what you choose: a namespace created here joins the order last and clears the status", async () => {
    render(<Setup />);
    await userEvent.click(await screen.findByRole("radio", { name: "Only what you choose" }, WAIT));
    await userEvent.click(await screen.findByRole("checkbox", { name: "Read ns-a" }, WAIT));
    await userEvent.click(screen.getByRole("checkbox", { name: "Read ns-b" }));
    await userEvent.click(screen.getByRole("button", { name: "Move ns-b up" }));
    expect(screen.getByRole("status")).toHaveTextContent("ns-b moved to 1 of 2");
    vi.mocked(listMine).mockResolvedValue([...ROWS, row("nightly-bot")]);
    invalidateShared();
    await userEvent.type(screen.getByLabelText("New namespace name"), "nightly-bot");
    await userEvent.click(screen.getByRole("button", { name: "Create namespace" }));
    const order = screen.getByRole("list", { name: "Search order" });
    await waitFor(() => expect(within(order).getAllByRole("listitem")).toHaveLength(3), WAIT);
    expect(within(order).getAllByRole("listitem")[2]).toHaveTextContent("nightly-bot");
    expect(screen.getByRole("status")).toHaveTextContent("");
    // The button stays disabled over the emptied field, which takes the focus.
    expect(screen.getByLabelText("New namespace name")).toHaveFocus();
    // The name was read first, and registered as no namespace was stored under it.
    expect(getNamespace).toHaveBeenCalledExactlyOnceWith({ org: ORG, namespace: "nightly-bot" });
    expect(registerNamespace).toHaveBeenCalledExactlyOnceWith(
      { org: ORG, namespace: "nightly-bot" },
      { owner_email: "a@x", description: "Namespace for a token" },
    );
  });

  it("only what you choose: a name that exists and is listed is ticked, and nothing is written", async () => {
    vi.mocked(getNamespace).mockResolvedValueOnce(storedNs("ns-b"));
    render(<Setup />);
    await createNamespaceNamed("ns-b");
    await waitFor(() => expect(screen.getByRole("checkbox", { name: "Read ns-b" })).toBeChecked(), WAIT);
    expect(toast).toHaveBeenCalledExactlyOnceWith("ns-b already exists: ticked it", "info");
    expect(registerNamespace).not.toHaveBeenCalled();
    expect(screen.getByLabelText("New namespace name")).toHaveValue("");
    // The button stays disabled over the emptied field, which takes the focus.
    expect(screen.getByLabelText("New namespace name")).toHaveFocus();
    // At the role the person holds there, as its checkbox ticks it: a created one is at admin.
    expect((await create()).namespaces).toEqual([{ namespace: "ns-b", role: "writer" }]);
  });

  it("only what you choose: a ticked name that exists keeps its place and its role", async () => {
    vi.mocked(getNamespace).mockResolvedValueOnce(storedNs("ns-a"));
    render(<Setup />);
    await userEvent.click(await screen.findByRole("radio", { name: "Only what you choose" }, WAIT));
    await userEvent.click(await screen.findByRole("checkbox", { name: "Read ns-a" }, WAIT));
    await pickOption(/^Role on ns-a$/, /^Viewer$/);
    await userEvent.click(screen.getByRole("checkbox", { name: "Read ns-b" }));
    await createNamespaceNamed("ns-a");
    // Nothing was ticked, and the notice does not say it was.
    await waitFor(
      () => expect(toast).toHaveBeenCalledExactlyOnceWith("ns-a already exists and is ticked", "info"),
      WAIT,
    );
    expect(registerNamespace).not.toHaveBeenCalled();
    expect((await create()).namespaces).toEqual([
      { namespace: "ns-a", role: "viewer" },
      { namespace: "ns-b", role: "writer" },
    ]);
  });

  it("only what you choose: a name that exists and is listed as a repository is ticked there", async () => {
    vi.mocked(getNamespace).mockResolvedValueOnce(storedNs("code-x"));
    render(<Setup />);
    await createNamespaceNamed("code-x");
    await waitFor(() => expect(screen.getByRole("checkbox", { name: "Read org/x branch main" })).toBeChecked(), WAIT);
    expect(toast).toHaveBeenCalledExactlyOnceWith("code-x already exists: ticked it", "info");
    expect(registerNamespace).not.toHaveBeenCalled();
    // Read-only, as its checkbox ticks it.
    expect((await create()).namespaces).toEqual([{ namespace: "code-x", role: "viewer" }]);
  });

  it.each([
    ["exists and is not listed", storedNs("elsewhere"), "elsewhere already exists. Choose another name."],
    [
      "was deleted, though the list still holds it",
      storedNs("ns-b", { active: false }),
      "ns-b is the name of a deleted namespace. Choose another name.",
    ],
  ])(
    "only what you choose: a name whose namespace %s is the field's error, and nothing is ticked or written",
    async (_which, stored, words) => {
      vi.mocked(getNamespace).mockResolvedValueOnce(stored);
      render(<Setup />);
      await createNamespaceNamed(stored.namespace);
      const field = screen.getByLabelText("New namespace name");
      await waitFor(() => expect(field).toHaveAccessibleDescription(words), WAIT);
      expect(field).toHaveAttribute("aria-invalid", "true");
      expect(field).toHaveFocus();
      expect(field).toHaveValue(stored.namespace);
      expect(registerNamespace).not.toHaveBeenCalled();
      expect(screen.queryByRole("list", { name: "Search order" })).toBeNull();
      expect(toast).not.toHaveBeenCalled();
      expect(await axeViolations(field.closest("fieldset") as HTMLElement)).toEqual([]);
      // The reason goes once the name changes.
      await userEvent.type(field, "-2");
      expect(field).not.toHaveAttribute("aria-invalid");
    },
  );

  it.each([
    ["a listed namespace", "ns-b", storedNs("ns-b")],
    ["an unlisted namespace", "elsewhere", storedNs("elsewhere")],
    ["no namespace", "nightly-bot", null],
  ])("only what you choose: %s the read answers for a name edited since is dropped", async (_what, name, late) => {
    let settle!: (answer: NamespaceInfo | null) => void;
    vi.mocked(getNamespace).mockReturnValueOnce(
      new Promise((resolve) => {
        settle = resolve;
      }),
    );
    render(<Setup />);
    await createNamespaceNamed(name);
    const field = screen.getByLabelText("New namespace name");
    await userEvent.type(field, "-2");
    // The form has acted on the answer once this resolves.
    await act(async () => {
      settle(late);
      await new Promise((done) => setTimeout(done));
    });
    // Neither the old name's tick or reason, nor its register.
    expect(screen.queryByRole("list", { name: "Search order" })).toBeNull();
    expect(field).not.toHaveAttribute("aria-invalid");
    expect(field).toHaveValue(`${name}-2`);
    expect(registerNamespace).not.toHaveBeenCalled();
    expect(toast).not.toHaveBeenCalled();
    // The button is free for the name as it stands.
    await waitFor(() => expect(screen.getByRole("button", { name: "Create namespace" })).toBeEnabled(), WAIT);
  });

  // Holds the read of the name; the form has acted on the answer once the returned promise resolves.
  const heldNameRead = () => {
    let settle!: (answer: NamespaceInfo | null) => void;
    vi.mocked(getNamespace).mockReturnValueOnce(
      new Promise((resolve) => {
        settle = resolve;
      }),
    );
    return (answer: NamespaceInfo | null) =>
      act(async () => {
        settle(answer);
        await new Promise((done) => setTimeout(done));
      });
  };

  it("only what you choose: a keystroke the field strips leaves the create waiting on its read", async () => {
    const answer = heldNameRead();
    render(<Setup />);
    await createNamespaceNamed("ns-b");
    const field = screen.getByLabelText("New namespace name");
    await userEvent.type(field, " ");
    expect(field).toHaveValue("ns-b");
    await answer(storedNs("ns-b"));
    // The name is the one that was read, so its answer stands.
    await waitFor(() => expect(screen.getByRole("checkbox", { name: "Read ns-b" })).toBeChecked(), WAIT);
    expect(toast).toHaveBeenCalledExactlyOnceWith("ns-b already exists: ticked it", "info");
    expect(registerNamespace).not.toHaveBeenCalled();
  });

  it("only what you choose: a control the person moved to while the name was read keeps the focus", async () => {
    const answer = heldNameRead();
    render(<Setup />);
    await createNamespaceNamed("ns-b");
    const tokenName = screen.getByLabelText("Name");
    await userEvent.click(tokenName);
    await answer(storedNs("ns-b"));
    await waitFor(() => expect(screen.getByRole("checkbox", { name: "Read ns-b" })).toBeChecked(), WAIT);
    expect(tokenName).toHaveFocus();
  });

  it.each(["kept", "lost", "failed"])(
    "keeps focus inside the form across a delayed registration (%s)",
    async (result) => {
      let stored!: () => void;
      vi.mocked(registerNamespace).mockImplementationOnce(
        () =>
          new Promise((resolve) => {
            stored = () => resolve({ registered: true, created: true, namespace: "weekly-review", updated_at: "" });
          }),
      );
      render(<Setup />);
      await userEvent.click(await screen.findByRole("radio", { name: "Standard token" }, WAIT));
      await createNamespaceNamed("weekly-review");
      await waitFor(() => expect(registerNamespace).toHaveBeenCalledTimes(1), WAIT);
      let listed!: () => void;
      vi.mocked(listMine).mockImplementationOnce(
        () =>
          new Promise((resolve, reject) => {
            listed = () =>
              result === "failed"
                ? reject(new Error("down"))
                : resolve([...(result === "kept" ? ROWS : []), row("weekly-review")]);
          }),
      );
      const box = screen.getByRole("checkbox", { name: "Read ns-a" });
      await userEvent.click(box);
      expect(box).toHaveFocus();
      await act(async () => stored());
      await waitFor(() => expect(listMine).toHaveBeenCalledTimes(2), WAIT);
      expect(box).toHaveFocus();
      expect(box).toBeChecked();
      expect(screen.getByRole("button", { name: /Create token/ })).toBeDisabled();
      await act(async () => listed());
      if (result === "failed") {
        expect(await screen.findByRole("button", { name: "Retry loading namespaces" }, WAIT)).toBeVisible();
        expect(screen.getByRole("button", { name: /Create token/ })).toBeDisabled();
      } else {
        expect(await screen.findByRole("checkbox", { name: "Read weekly-review" }, WAIT)).toBeChecked();
      }
      if (result === "kept") expect(box).toHaveFocus();
      else expect(screen.getByLabelText("New namespace name")).toHaveFocus();
      expect(createToken).not.toHaveBeenCalled();
      if (result === "lost") {
        expect(await create()).toMatchObject({
          namespaces: [{ namespace: "weekly-review", role: "admin" }],
          saves_to: "weekly-review",
        });
      }
    },
  );

  it.each(["skip", "pending", "downgrade"])("rechecks earlier choices on a fresh list (%s)", async (stage) => {
    vi.mocked(registerNamespace).mockResolvedValueOnce({
      registered: true,
      created: true,
      namespace: "weekly-review",
      updated_at: "",
    });
    render(<Setup />);
    await userEvent.click(await screen.findByRole("radio", { name: "Standard token" }, WAIT));
    await userEvent.click(screen.getByRole("radio", { name: "Only what you choose" }));
    await userEvent.click(await screen.findByRole("checkbox", { name: "Read ns-a" }, WAIT));
    if (stage !== "skip") {
      await userEvent.click(screen.getByRole("checkbox", { name: "Read ns-b" }));
      await pickOption(/Role on ns-b/, /^Viewer$/);
    }
    vi.mocked(listMine).mockResolvedValueOnce(ROWS);
    await createNamespaceNamed("weekly-review");
    const skip = stage === "skip";
    const retry = await screen.findByRole("button", { name: skip ? "Stop waiting" : "Retry loading namespaces" }, WAIT);
    const a = stage === "pending" ? row("ns-a", { status: "pending" }) : row("ns-a", { role: "viewer" });
    vi.mocked(listMine).mockResolvedValueOnce(skip ? [] : [row("weekly-review"), row("ns-b"), a]);
    await userEvent.click(retry);
    await waitFor(() => expect(listMine).toHaveBeenCalledTimes(3), WAIT);
    if (skip) {
      expect(await screen.findByText("No namespaces are available for this token yet.", undefined, WAIT)).toBeVisible();
      expect(screen.queryByRole("list", { name: "Search order" })).toBeNull();
      expect(screen.getByRole("button", { name: /Create token/ })).toBeDisabled();
      expect(createToken).not.toHaveBeenCalled();
      return;
    }
    expect(await screen.findByRole("checkbox", { name: "Read weekly-review" }, WAIT)).toBeChecked();
    expect(await create()).toMatchObject({
      namespaces: [
        ...(stage === "pending" ? [] : [{ namespace: "ns-a", role: "viewer" }]),
        { namespace: "ns-b", role: "viewer" },
        { namespace: "weekly-review", role: "admin" },
      ],
      saves_to: "weekly-review",
    });
  });

  it("only what you choose: a failed read of the name stops the create, and nothing is written", async () => {
    const failure = new ApiError({ status: 503, code: "OVERLOADED", message: "busy" });
    vi.mocked(getNamespace).mockRejectedValueOnce(failure);
    render(<Setup />);
    await createNamespaceNamed("nightly-bot");
    // Worded as a read: nothing was sent to be saved.
    await waitFor(
      () => expect(toastError).toHaveBeenCalledExactlyOnceWith("Failed to create namespace", failure, { read: true }),
      WAIT,
    );
    expect(registerNamespace).not.toHaveBeenCalled();
    expect(screen.queryByRole("list", { name: "Search order" })).toBeNull();
    expect(screen.getByLabelText("New namespace name")).toHaveValue("nightly-bot");
  });

  it("only what you choose: a new name the server refuses to read is created", async () => {
    vi.mocked(getNamespace).mockRejectedValueOnce(new ApiError({ status: 403, code: "AUTH_INSUFFICIENT" }));
    render(<Setup />);
    await createNamespaceNamed("nightly-bot");
    await waitFor(() => expect(toast).toHaveBeenCalledExactlyOnceWith("Created nightly-bot", "ok"), WAIT);
    expect(registerNamespace).toHaveBeenCalledTimes(1);
    expect(toastError).not.toHaveBeenCalled();
  });

  it("only what you choose: a name the server refuses to read is left to the register call", async () => {
    // The answer for a name the person holds no role on, whether or not it is registered.
    vi.mocked(getNamespace).mockRejectedValueOnce(new ApiError({ status: 403, code: "AUTH_INSUFFICIENT" }));
    const refused = new ApiError({ status: 403, code: "AUTH_INSUFFICIENT", message: "only an admin changes it" });
    vi.mocked(registerNamespace).mockRejectedValueOnce(refused);
    render(<Setup />);
    await createNamespaceNamed("theirs");
    await waitFor(
      () => expect(toastError).toHaveBeenCalledExactlyOnceWith("Failed to create namespace", refused, { read: false }),
      WAIT,
    );
    expect(registerNamespace).toHaveBeenCalledTimes(1);
    expect(screen.queryByRole("list", { name: "Search order" })).toBeNull();
  });

  // The read answered no namespace and the register one: the name was registered in between.
  // A name the server refused to read and lets the caller update gets the same notice.
  it("only what you choose: a name registered since the read says its settings were changed", async () => {
    vi.mocked(registerNamespace).mockResolvedValueOnce({
      registered: true,
      created: false,
      namespace: "ns-a",
      updated_at: "",
    });
    render(<Setup />);
    await userEvent.click(await screen.findByRole("radio", { name: "Only what you choose" }, WAIT));
    await userEvent.type(screen.getByLabelText("New namespace name"), "ns-a");
    await userEvent.click(screen.getByRole("button", { name: "Create namespace" }));
    await waitFor(
      () =>
        expect(toast).toHaveBeenCalledWith("ns-a already exists: its settings were changed", "info", { stays: true }),
      WAIT,
    );
    expect(toast).not.toHaveBeenCalledWith(expect.stringMatching(/^Created ns-a/), "ok");
  });

  it("only what you choose on a touch screen: no grip to drag, and the hint names the arrows", async () => {
    vi.stubGlobal(
      "matchMedia",
      vi.fn((q: string) => ({
        matches: q === "(pointer: coarse)",
        addEventListener: vi.fn(),
        removeEventListener: vi.fn(),
      })),
    );
    render(<Setup />);
    await userEvent.click(await screen.findByRole("radio", { name: "Only what you choose" }, WAIT));
    await userEvent.click(await screen.findByRole("checkbox", { name: "Read ns-a" }, WAIT));
    await userEvent.click(screen.getByRole("checkbox", { name: "Read ns-b" }));
    const order = screen.getByRole("list", { name: "Search order" });
    expect(order.querySelector("[draggable]")).toBeNull();
    expect(screen.getByText(/Use a row's arrows to change the order/)).toBeInTheDocument();
  });

  it("only what you choose: a row dragged onto another takes its place", async () => {
    render(<Setup />);
    await userEvent.click(await screen.findByRole("radio", { name: "Only what you choose" }, WAIT));
    for (const ns of ["ns-a", "ns-b", "ns-c"]) {
      await userEvent.click(await screen.findByRole("checkbox", { name: `Read ${ns}` }, WAIT));
    }
    const items = within(screen.getByRole("list", { name: "Search order" })).getAllByRole("listitem");
    const data = { effectAllowed: "", setData: vi.fn(), getData: vi.fn(), setDragImage: vi.fn() };
    const grip = (li: HTMLElement) => li.querySelector("[draggable]") as HTMLElement;
    // Only the grip drags: a press on the row's role or arrows stays a press.
    expect(items[0]).not.toHaveAttribute("draggable");
    fireEvent.dragStart(grip(items[2]), { dataTransfer: data });
    fireEvent.dragOver(items[0], { dataTransfer: data });
    fireEvent.drop(items[0], { dataTransfer: data });
    const order = within(screen.getByRole("list", { name: "Search order" }))
      .getAllByRole("listitem")
      .map((li) => li.textContent?.match(/ns-[abc]/)?.[0]);
    expect(order).toEqual(["ns-c", "ns-a", "ns-b"]);
    expect(screen.getByRole("status")).toHaveTextContent("ns-c moved to 1 of 3");
    const now = () => within(screen.getByRole("list", { name: "Search order" })).getAllByRole("listitem");
    const names = () => now().map((li) => li.textContent?.match(/ns-[abc]/)?.[0]);
    // Downward too.
    fireEvent.dragStart(grip(now()[0]), { dataTransfer: data });
    fireEvent.dragOver(now()[2], { dataTransfer: data });
    fireEvent.drop(now()[2], { dataTransfer: data });
    expect(names()).toEqual(["ns-a", "ns-b", "ns-c"]);
    // A drop on its own place changes nothing.
    fireEvent.dragStart(grip(now()[1]), { dataTransfer: data });
    fireEvent.drop(now()[1], { dataTransfer: data });
    expect(names()).toEqual(["ns-a", "ns-b", "ns-c"]);
    fireEvent.dragStart(grip(now()[2]), { dataTransfer: data });
    fireEvent.dragOver(now()[0], { dataTransfer: data });
    fireEvent.drop(now()[0], { dataTransfer: data });
    expect((await create()).namespaces.map((n) => (typeof n === "string" ? n : n.namespace))).toEqual([
      "ns-c",
      "ns-a",
      "ns-b",
    ]);
  });

  it("only what you choose: a collection at Writer is not where it saves, and the hint says so", async () => {
    const mine = [...ROWS, row("col-team")];
    vi.mocked(listMine).mockResolvedValue(mine);
    useStore.setState({ myNamespaces: mine });
    render(<Setup />);
    await userEvent.click(await screen.findByRole("radio", { name: "Only what you choose" }, WAIT));
    await userEvent.click(await screen.findByRole("checkbox", { name: "Read the collection col-team" }, WAIT));
    expect(screen.getByTestId("token-saves-nowhere")).toHaveTextContent(
      "Nowhere by default: a call names where it saves.",
    );
    expect(
      screen.getByText(/^To give it a default, tick a memory namespace, not a collection, with Writer\.$/),
    ).toBeInTheDocument();
  });

  it("the token list never names a collection as where a token saves now", async () => {
    const mine = [row("team-y", { role: "viewer" }), row("col-team", { role: "writer" })];
    vi.mocked(listMine).mockResolvedValue(mine);
    useStore.setState({ myNamespaces: mine });
    vi.mocked(listTokens).mockResolvedValue([
      {
        name: "bot",
        sa_subject: "sa:bot",
        namespaces: ["team-y", "col-team"],
        roles: ["writer"],
        ns_roles: { "team-y": "writer", "col-team": "writer" },
        saves_to: "team-y",
        yours: true,
        ttl_days: 90,
        created_by: "me",
        created_at: null,
        expires_at: null,
        revoked_at: null,
        revoked_by: "",
      },
    ]);
    try {
      render(<Setup />);
      expect(
        await screen.findByText(/saves nowhere by default now; can't write to team-y/, undefined, WAIT),
      ).toBeInTheDocument();
    } finally {
      vi.mocked(listTokens).mockResolvedValue([]);
    }
  });

  it("only what you choose: a repository at Writer alone only reads, since a repository is always read", async () => {
    const mine = ROWS.map((r) => (r.namespace === "code-x" ? { ...r, role: "writer" as const } : r));
    vi.mocked(listMine).mockResolvedValue(mine);
    useStore.setState({ myNamespaces: mine });
    render(<Setup />);
    await userEvent.click(await screen.findByRole("radio", { name: "Only what you choose" }, WAIT));
    await userEvent.click(await screen.findByRole("checkbox", { name: "Read org/x branch main" }, WAIT));
    expect(screen.getByTestId("token-saves-nowhere")).toHaveTextContent("Nowhere: this token only reads.");
  });

  it("only what you choose with nothing writable says it saves nowhere", async () => {
    render(<Setup />);
    await userEvent.click(await screen.findByRole("radio", { name: "Only what you choose" }, WAIT));
    await screen.findByRole("checkbox", { name: "Read ns-a" }, WAIT);
    expect(screen.getByRole("button", { name: /Create token/ })).toBeDisabled();
    await userEvent.click(screen.getByRole("checkbox", { name: "Read ns-c" }));
    expect(screen.getByTestId("token-saves-nowhere")).toHaveTextContent("Nowhere: this token only reads.");
    expect(await create()).not.toHaveProperty("saves_to");
  });

  it("only what you choose: where it saves is a ticked namespace it writes, in search order, and is sent", async () => {
    const mine = [...ROWS, row("col-team"), row("bench-x", { kind: "bench" })];
    vi.mocked(listMine).mockResolvedValue(mine);
    useStore.setState({ myNamespaces: mine });
    render(<Setup />);
    await userEvent.click(await screen.findByRole("radio", { name: "Only what you choose" }, WAIT));
    for (const ns of ["ns-c", "col-team", "bench-x", "ns-b", "ns-a"]) {
      const name = ns === "col-team" ? "Read the collection col-team" : `Read ${ns}`;
      await userEvent.click(await screen.findByRole("checkbox", { name }, WAIT));
    }
    await userEvent.click(screen.getByRole("checkbox", { name: "Read org/x branch main" }));
    // The first it writes by default: ns-c is read-only, a collection, a bench corpus and a
    // repository are never where memories go.
    expect(savesTo()).toHaveTextContent(/^ns-b/);
    const options = await openOptions(/Saves memories to/);
    for (const ns of ["ns-c", "col-team", "bench-x", "org/x · main", "code-x"]) {
      expect(within(options).queryByText(ns)).not.toBeInTheDocument();
    }
    const text = options.textContent ?? "";
    expect(text.indexOf("ns-b")).toBeLessThan(text.indexOf("ns-a"));
    await userEvent.click(within(options).getByText("ns-a"));
    // A move does not move the pick.
    await userEvent.click(screen.getByRole("button", { name: "Move ns-a up" }));
    expect(savesTo()).toHaveTextContent(/^ns-a/);
    expect((await create()).saves_to).toBe("ns-a");
  });

  it("only what you choose: with no pick the target is the first in search order, and follows a move", async () => {
    render(<Setup />);
    await userEvent.click(await screen.findByRole("radio", { name: "Only what you choose" }, WAIT));
    await userEvent.click(await screen.findByRole("checkbox", { name: "Read ns-b" }, WAIT));
    await userEvent.click(screen.getByRole("checkbox", { name: "Read ns-a" }));
    expect(savesTo()).toHaveTextContent(/^ns-b/);
    await userEvent.click(screen.getByRole("button", { name: "Move ns-a up" }));
    expect(savesTo()).toHaveTextContent(/^ns-a/);
    // Nothing was picked, so nothing was taken away.
    expect(screen.queryByText(/now: /)).toBeNull();
    expect((await create()).saves_to).toBe("ns-a");
  });

  it("only what you choose: a pick that a tick or a role takes away gives way to the first, and says why", async () => {
    render(<Setup />);
    await userEvent.click(await screen.findByRole("radio", { name: "Only what you choose" }, WAIT));
    await userEvent.click(await screen.findByRole("checkbox", { name: "Read ns-a" }, WAIT));
    await userEvent.click(screen.getByRole("checkbox", { name: "Read ns-b" }));
    await pickOption(/Saves memories to/, /^ns-b$/);
    await pickOption(/^Role on ns-b$/, /^Viewer$/);
    expect(savesTo()).toHaveTextContent(/^ns-a/);
    expect(savesTo()).toHaveAccessibleDescription("Saves to ns-a now: it can no longer write to ns-b.");
    // A move says where it saves itself: the note about the dropped pick goes.
    await userEvent.click(screen.getByRole("button", { name: "Move ns-b up" }));
    expect(screen.queryByText(/now: /)).toBeNull();
    await pickOption(/^Role on ns-b$/, /^Writer$/);
    await pickOption(/Saves memories to/, /^ns-b$/);
    await userEvent.click(screen.getByRole("checkbox", { name: "Read ns-b" }));
    expect(savesTo()).toHaveAccessibleDescription("Saves to ns-a now: ns-b is no longer ticked.");
    // The hint is read out when it changes.
    expect(screen.getByText("Saves to ns-a now: ns-b is no longer ticked.")).toHaveAttribute("aria-live", "polite");
    await userEvent.click(screen.getByRole("checkbox", { name: "Read ns-a" }));
    expect(screen.getByTestId("token-saves-nowhere")).toHaveTextContent("Nowhere: this token only reads.");
    // ns-a was only the default, never picked: nothing was taken away, so no note.
    expect(screen.queryByText(/now: /)).toBeNull();
    await userEvent.click(screen.getByRole("checkbox", { name: "Read ns-a" }));
    await pickOption(/Saves memories to/, /^ns-a$/);
    await userEvent.click(screen.getByRole("checkbox", { name: "Read ns-a" }));
    expect(screen.getByText("Saves nowhere now: ns-a is no longer ticked.")).toBeInTheDocument();
  });

  it("everything: a collection is never offered as where it saves", async () => {
    const mine = [...ROWS, row("col-team")];
    vi.mocked(listMine).mockResolvedValue(mine);
    useStore.setState({ myNamespaces: mine });
    render(<Setup />);
    await waitFor(() => expect(savesTo()).toHaveTextContent(/^ns-a/), WAIT);
    const options = await openOptions(/Saves memories to/);
    expect(within(options).queryByText("col-team")).not.toBeInTheDocument();
  });

  it("the result names what the token reads and where it saves, as the server minted it", async () => {
    vi.mocked(createToken).mockResolvedValueOnce(created({ namespaces: ["ns-a", "*", "code-secret"] }));
    render(<Setup />);
    await waitFor(() => expect(savesTo()).toHaveTextContent(/^ns-a/), WAIT);
    await create();
    expect(await screen.findByTestId("minted-token-scope", undefined, WAIT)).toHaveTextContent(
      "Reads everything you belong to, including namespaces you join later, plus org/secret · main. Saves to ns-a.",
    );
    expect(screen.getByLabelText(/^Connect/)).toHaveTextContent("Claude Code");
    expect(screen.getByTestId("claude-code-recommended")).toBeInTheDocument();
    expect(screen.getByTestId("claude-code-recommended")).toHaveTextContent(
      "server_url=http://loom.test/mcp?toolset=coding&schema_profile=plugin",
    );
  });

  it("the Codex setup follows codex mcp add with the output limit tables to append", async () => {
    vi.mocked(createToken).mockResolvedValueOnce(created());
    render(<Setup />);
    await waitFor(() => expect(savesTo()).toHaveTextContent(/^ns-a/), WAIT);
    await create();
    await pickOption(/^Connect/, /^Codex$/);
    const command = await screen.findByText(/^codex mcp add loom /, undefined, WAIT);
    const tables = screen.getByText(/^\[mcp_servers\.loom\.tools\.loom_code_read\]/);
    expect(tables.textContent).toBe(codexToolTables().trimStart());
    expect(command.compareDocumentPosition(tables) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(screen.getByText(/^Then append each of these tables that/)).toHaveTextContent(
      "Then append each of these tables that ~/.codex/config.toml lacks: codex mcp add sets no output limit, and without one Codex cuts a long Loom reply.",
    );
  });

  it("the token form offers no toolset, and the token is made without one", async () => {
    render(<Setup />);
    await waitFor(() => expect(savesTo()).toHaveTextContent(/^ns-a/), WAIT);
    expect(screen.queryByRole("radio", { name: "Client default" })).toBeNull();
    expect(await create()).not.toHaveProperty("toolset");
  });

  it("the created dialog offers the toolsets under Connect for an MCP client, and none for a script", async () => {
    render(<Setup />);
    await waitFor(() => expect(savesTo()).toHaveTextContent(/^ns-a/), WAIT);
    await create();
    const dialog = await screen.findByRole("dialog", { name: "Token created" }, WAIT);
    const group = within(dialog).getByRole("radiogroup", { name: "Toolset" });
    expect(
      within(group)
        .getAllByRole("radio")
        .map((r) => r.getAttribute("aria-label")),
    ).toEqual(TOOLSETS);
    expect(within(group).getByRole("radio", { name: "Client default" })).toBeChecked();
    const connect = within(dialog).getByLabelText(/^Connect/);
    expect(connect.compareDocumentPosition(group) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(await axeViolations(dialog)).toEqual([]);
    await pickOption(/^Connect/, /^A script/);
    expect(within(dialog).queryByRole("radiogroup", { name: "Toolset" })).toBeNull();
  });

  it("the chosen toolset rides the client's command, and Client default takes it off", async () => {
    render(<Setup />);
    await waitFor(() => expect(savesTo()).toHaveTextContent(/^ns-a/), WAIT);
    await create();
    await screen.findByRole("dialog", { name: "Token created" }, WAIT);
    expect(mcpAdd()).toContain('"http://loom.test/mcp?toolset=coding&schema_profile=compact"');
    await pickToolset("Read only (context)");
    expect(mcpAdd()).toContain('"http://loom.test/mcp?toolset=context&schema_profile=compact"');
    // A chat client mounts it too.
    await pickOption(/^Connect/, /^Claude Desktop$/);
    expect(screen.getByText(/"mcp-remote"/).textContent).toContain('"http://loom.test/mcp?toolset=context"');
    await pickOption(/^Connect/, /^Claude Code$/);
    await pickToolset("Client default");
    expect(mcpAdd()).toContain('"http://loom.test/mcp?toolset=coding&schema_profile=compact"');
    expect(mcpAdd()).not.toContain("context");
  });

  it("the toolset picked is kept for the next token, and blocked storage starts from Client default", async () => {
    render(<Setup />);
    await waitFor(() => expect(savesTo()).toHaveTextContent(/^ns-a/), WAIT);
    await create();
    await screen.findByRole("dialog", { name: "Token created" }, WAIT);
    await pickToolset("Memory and read (core+context)");
    expect(localStorage.getItem(TOOLSET_KEY)).toBe("core+context");
    cleanup();
    vi.mocked(createToken).mockClear();
    render(<Setup />);
    await waitFor(() => expect(savesTo()).toHaveTextContent(/^ns-a/), WAIT);
    await create();
    await screen.findByRole("dialog", { name: "Token created" }, WAIT);
    expect(screen.getByRole("radio", { name: "Memory and read (core+context)" })).toBeChecked();
    expect(mcpAdd()).toContain('"http://loom.test/mcp?toolset=core+context&schema_profile=compact"');
    cleanup();
    vi.mocked(createToken).mockClear();
    const getItem = Storage.prototype.getItem;
    vi.spyOn(Storage.prototype, "getItem").mockImplementation(function (this: Storage, key: string) {
      if (key === TOOLSET_KEY) throw new DOMException("blocked", "SecurityError");
      return getItem.call(this, key);
    });
    render(<Setup />);
    await waitFor(() => expect(savesTo()).toHaveTextContent(/^ns-a/), WAIT);
    await create();
    await screen.findByRole("dialog", { name: "Token created" }, WAIT);
    expect(screen.getByRole("radio", { name: "Client default" })).toBeChecked();
  });

  it("an answer whose MCP URL names a toolset shows the one chosen, not both", async () => {
    vi.mocked(createToken).mockResolvedValueOnce(created({ mcp_url: "http://loom.test/mcp?toolset=core" }));
    localStorage.setItem(TOOLSET_KEY, "context");
    render(<Setup />);
    await waitFor(() => expect(savesTo()).toHaveTextContent(/^ns-a/), WAIT);
    await create();
    await screen.findByRole("dialog", { name: "Token created" }, WAIT);
    expect(mcpAdd()).toContain('"http://loom.test/mcp?toolset=context&schema_profile=compact"');
    expect(mcpAdd()?.match(/toolset=/g)).toHaveLength(1);
  });

  it("a My coding agent token's setup carries Coding and read when chosen", async () => {
    vi.mocked(createToken).mockResolvedValueOnce(created({ personal: true }));
    render(<QuickConnect onMinted={() => {}} onClose={() => {}} />);
    await userEvent.click(await screen.findByRole("button", { name: "Advanced setup" }, WAIT));
    await screen.findByRole("region", { name: "New token" }, WAIT);
    expect(await create()).toMatchObject({ personal: true });
    await screen.findByRole("dialog", { name: "Token created" }, WAIT);
    await pickToolset("Coding and read (coding+context)");
    expect(mcpAdd()).toContain('"http://loom.test/mcp?toolset=coding+context&schema_profile=compact"');
    expect(pluginUrl()).toBe("http://loom.test/mcp?toolset=coding+context&schema_profile=plugin");
    expect(screen.queryByTestId("plugin-keeps-coding-tools")).toBeNull();
  });

  it("a plugin cannot replace a selected toolset with coding", async () => {
    localStorage.setItem(TOOLSET_KEY, "context");
    render(<Setup />);
    await waitFor(() => expect(savesTo()).toHaveTextContent(/^ns-a/), WAIT);
    await create();
    await screen.findByRole("dialog", { name: "Token created" }, WAIT);
    const coding = "http://loom.test/mcp?toolset=coding&schema_profile=plugin";
    expect(screen.queryByTestId("claude-code-recommended")).toBeNull();
    expect(mcpAdd()).toContain('"http://loom.test/mcp?toolset=context&schema_profile=compact"');
    await pickToolset("Memory and read (core+context)");
    expect(screen.queryByTestId("claude-code-recommended")).toBeNull();
    await pickToolset("Case lookup (recall)");
    expect(screen.queryByTestId("claude-code-recommended")).toBeNull();
    expect(mcpAdd()).toContain("toolset=recall");
    await pickToolset("Client default");
    expect(pluginUrl()).toBe(coding);
    expect(screen.queryByTestId("plugin-keeps-coding-tools")).toBeNull();
  });

  it("the result of a `*` token whose claim names a collection names it, and no other", async () => {
    const rows = [...ROWS, row("col-r", { role: "viewer", kind: "collection", title: "Research" })];
    vi.mocked(listMine).mockResolvedValue(rows);
    useStore.setState({ myNamespaces: rows });
    vi.mocked(createToken).mockResolvedValueOnce(created({ namespaces: ["ns-a", "*", "col-r"] }));
    render(<Setup />);
    await screen.findByTestId("token-read-scope", undefined, WAIT);
    await create();
    expect(await screen.findByTestId("minted-token-scope", undefined, WAIT)).toHaveTextContent(
      /^Reads everything you belong to, including namespaces you join later, plus the collection Research, but no other collection\./,
    );
  });

  it.each(["failed", "pending", "refreshing"])(
    "keeps the new namespace when the original membership read is %s",
    async (first) => {
      let answer!: (rows: MyNamespaceEntry[]) => void;
      if (first === "failed") vi.mocked(listMine).mockRejectedValueOnce(new Error("down"));
      else vi.mocked(listMine).mockImplementationOnce(() => new Promise((resolve) => (answer = resolve)));
      let refresh!: (rows: MyNamespaceEntry[]) => void;
      if (first === "refreshing") vi.mocked(listMine).mockImplementationOnce(() => new Promise((r) => (refresh = r)));
      vi.mocked(listMine).mockResolvedValue([...ROWS, row("weekly-review")]);
      render(<Setup />);
      await userEvent.click(await screen.findByRole("radio", { name: "Standard token" }, WAIT));
      if (first === "failed") expect(await screen.findByText(/Could not load your namespaces/)).toBeInTheDocument();
      await userEvent.click(screen.getByRole("radio", { name: "Only what you choose" }));
      await userEvent.type(screen.getByLabelText("New namespace name"), "weekly-review");
      await userEvent.click(screen.getByRole("button", { name: "Create namespace" }));
      if (first === "refreshing") {
        await waitFor(() => expect(listMine).toHaveBeenCalledTimes(2), WAIT);
        await act(async () => answer(ROWS));
        expect(screen.queryByText(/Could not load your namespaces/)).not.toBeInTheDocument();
        expect(screen.getByRole("button", { name: /Create token/ })).toBeDisabled();
        await act(async () => refresh([...ROWS, row("weekly-review")]));
      }
      const read = { name: "Read weekly-review" };
      await screen.findByRole("checkbox", read, WAIT);
      if (first === "pending") await act(async () => answer(ROWS));
      expect(screen.queryByText(/Could not load your namespaces/)).not.toBeInTheDocument();
      expect(screen.getByRole("checkbox", read)).toBeChecked();
      expect(screen.getByRole("button", { name: /Create token/ })).toBeEnabled();
      expect(createToken).not.toHaveBeenCalled();
    },
  );

  it.each(["loading", "failed"])("keeps the first registered name while its grant read is %s", async (stage) => {
    render(<Setup />);
    await userEvent.click(await screen.findByRole("radio", { name: "Standard token" }, WAIT));
    await userEvent.click(screen.getByRole("radio", { name: "Only what you choose" }));
    await screen.findByRole("checkbox", { name: "Read ns-a" }, WAIT);
    let respond!: (rows: MyNamespaceEntry[]) => void;
    const first = [...ROWS, row("weekly-review")];
    if (stage === "failed") vi.mocked(listMine).mockRejectedValueOnce(new Error("down"));
    vi.mocked(listMine).mockImplementationOnce(() => new Promise((resolve) => (respond = resolve)));
    const input = screen.getByLabelText("New namespace name");
    const createNamespace = screen.getByRole("button", { name: "Create namespace" });
    await userEvent.type(input, "weekly-review");
    await userEvent.click(createNamespace);
    await waitFor(() => expect(input).toHaveValue(""), WAIT);
    await userEvent.type(input, "nightly-bot");
    expect(createNamespace).toBeDisabled();
    if (stage === "failed") {
      await userEvent.click(await screen.findByRole("button", { name: "Retry loading namespaces" }, WAIT));
      expect(createNamespace).toBeDisabled();
    }
    expect(registerNamespace).toHaveBeenCalledTimes(1);
    await act(async () => respond(first));
    expect(await screen.findByRole("checkbox", { name: "Read weekly-review" }, WAIT)).toBeChecked();
    expect(input).toHaveValue("nightly-bot");
    expect(createNamespace).toBeEnabled();
    vi.mocked(listMine).mockResolvedValue([...first, row("nightly-bot")]);
    await userEvent.click(createNamespace);
    expect(await screen.findByRole("checkbox", { name: "Read nightly-bot" }, WAIT)).toBeChecked();
    expect(screen.getByRole("checkbox", { name: "Read weekly-review" })).toBeChecked();
    expect(registerNamespace).toHaveBeenCalledTimes(2);
  });

  it("explains a one-time storage refusal inside the namespace request and retries", async () => {
    vi.mocked(listMine).mockRejectedValueOnce(new DOMException("blocked", "SecurityError"));
    render(<Setup />);
    expect(await screen.findByText(/Allow site storage for Loom to read your session/, {}, WAIT)).toBeVisible();
    expect(screen.queryByText(/Check your connection/)).not.toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Retry loading namespaces" }));
    await waitFor(() => expect(savesTo()).toHaveTextContent(/^ns-a/), WAIT);
    expect(screen.queryByText(/Allow site storage/)).not.toBeInTheDocument();
    expect(listMine).toHaveBeenCalledTimes(2);
  });

  it.each(["missing", "pending", "claim", "skip"])("waits for the new grant (%s)", async (stage) => {
    vi.mocked(registerNamespace).mockResolvedValueOnce({
      registered: true,
      created: true,
      namespace: "weekly-review",
      updated_at: "",
    });
    render(<Setup />);
    await userEvent.click(await screen.findByRole("radio", { name: "Standard token" }, WAIT));
    await userEvent.click(screen.getByRole("radio", { name: "Only what you choose" }));
    await userEvent.click(await screen.findByRole("checkbox", { name: "Read ns-a" }, WAIT));
    const input = screen.getByLabelText("New namespace name");
    const add = screen.getByRole("button", { name: "Create namespace" });
    await userEvent.type(input, "weekly-review");
    const pending = row("weekly-review", { status: "pending" });
    const claim = row("weekly-review", { role: "jwt", token_role: "admin" });
    const first = stage === "pending" ? pending : stage === "claim" ? claim : null;
    vi.mocked(listMine).mockResolvedValueOnce(first ? [...ROWS, first] : ROWS);
    await userEvent.click(add);
    await waitFor(() => expect(listMine).toHaveBeenCalledTimes(2), WAIT);
    expect(screen.getByText(/Your access is not listed yet/)).toHaveTextContent("Created weekly-review");
    await userEvent.type(input, "nightly-bot");
    expect(add).toBeDisabled();
    expect(screen.getByRole("button", { name: /Create token/ })).toBeDisabled();
    const skip = stage === "skip";
    const fresh = skip ? ROWS : [...ROWS, row("weekly-review")];
    vi.mocked(listMine).mockResolvedValue(fresh);
    await userEvent.click(screen.getByRole("button", { name: skip ? "Stop waiting" : "Retry loading namespaces" }));
    expect(input).toHaveFocus();
    expect(await screen.findByRole("checkbox", { name: "Read ns-a" }, WAIT)).toBeChecked();
    if (!skip) expect(screen.getByLabelText("Role on weekly-review")).toHaveTextContent("Admin");
    expect(listMine).toHaveBeenCalledTimes(3);
    expect(screen.queryByText(/Your access is not listed yet/)).not.toBeInTheDocument();
    expect(input).toHaveValue("nightly-bot");
    expect(add).toBeEnabled();
    expect(screen.getByRole("button", { name: /Create token/ })).toBeEnabled();
    expect(registerNamespace).toHaveBeenCalledTimes(1);
    vi.mocked(listMine).mockResolvedValue([...fresh, row("nightly-bot")]);
    await userEvent.click(add);
    expect(await screen.findByRole("checkbox", { name: "Read nightly-bot" }, WAIT)).toBeChecked();
    const choice = screen.queryByRole("checkbox", { name: "Read weekly-review" });
    if (skip) expect(choice).toBeNull();
    else expect(choice).toBeChecked();
    expect(registerNamespace).toHaveBeenCalledTimes(2);
    expect(createToken).not.toHaveBeenCalled();
  });

  it("keeps only the current save destination in the retry hint", async () => {
    vi.mocked(registerNamespace).mockResolvedValueOnce({
      registered: true,
      created: true,
      namespace: "weekly-review",
      updated_at: "",
    });
    render(<Setup />);
    await userEvent.click(await screen.findByRole("radio", { name: "Standard token" }, WAIT));
    await userEvent.click(screen.getByRole("radio", { name: "Only what you choose" }));
    await userEvent.click(await screen.findByRole("checkbox", { name: "Read ns-a" }, WAIT));
    await userEvent.click(screen.getByRole("checkbox", { name: "Read ns-b" }));
    await pickOption(/Saves memories to/, /^ns-b$/);
    vi.mocked(listMine).mockResolvedValueOnce([row("ns-a")]);
    await createNamespaceNamed("weekly-review");
    const retry = await screen.findByRole("button", { name: "Retry loading namespaces" }, WAIT);
    const old = "Saves to ns-a now: ns-b is no longer ticked.";
    expect(savesTo()).toHaveAccessibleDescription(old);
    vi.mocked(listMine).mockResolvedValueOnce([row("weekly-review")]);
    await userEvent.click(retry);
    expect(await screen.findByRole("checkbox", { name: "Read weekly-review" }, WAIT)).toBeChecked();
    expect(savesTo()).toHaveTextContent("weekly-review");
    expect(screen.queryByText(old)).toBeNull();
    expect(savesTo()).not.toHaveAccessibleDescription(old);
    expect((await create()).saves_to).toBe("weekly-review");
  });

  it("does not offer token claims as grants for a new token", async () => {
    vi.mocked(registerNamespace).mockResolvedValueOnce({
      registered: true,
      created: false,
      namespace: "project",
      updated_at: "",
    });
    const claim = (name: string) => row(name, { role: "jwt", token_role: "admin" });
    vi.mocked(listMine)
      .mockResolvedValueOnce([...ROWS, claim("sealed")])
      .mockResolvedValueOnce([...ROWS, claim("sealed"), claim("project")]);
    render(<Setup />);
    await userEvent.click(await screen.findByRole("radio", { name: "Standard token" }, WAIT));
    await createNamespaceNamed("project");
    await waitFor(() => expect(toast).toHaveBeenCalled(), WAIT);
    expect(screen.queryByRole("checkbox", { name: "Read sealed" })).toBeNull();
    expect(screen.queryByRole("checkbox", { name: "Read project" })).toBeNull();
    expect(screen.queryByRole("list", { name: "Search order" })).toBeNull();
    expect(screen.getByRole("button", { name: /Create token/ })).toBeDisabled();
  });

  it.each(["repeat", "skip", "retry", "during", "failed before", "failed during"])(
    "keeps only usable choices across a delayed grant (%s)",
    async (stage) => {
      vi.mocked(registerNamespace).mockResolvedValueOnce({
        registered: true,
        created: true,
        namespace: "weekly-review",
        updated_at: "",
      });
      render(<Setup />);
      await userEvent.click(await screen.findByRole("radio", { name: "Standard token" }, WAIT));
      await userEvent.click(screen.getByRole("radio", { name: "Only what you choose" }));
      const box = () => screen.getByRole("checkbox", { name: "Read ns-a" });
      await userEvent.click(await screen.findByRole("checkbox", { name: "Read ns-a" }, WAIT));
      const failed = stage.startsWith("failed");
      if (failed) vi.mocked(listMine).mockRejectedValueOnce(new DOMException("blocked", "SecurityError"));
      else vi.mocked(listMine).mockResolvedValueOnce(ROWS);
      await createNamespaceNamed("weekly-review");
      const skip = stage === "skip";
      const next = skip ? "Stop waiting" : "Retry loading namespaces";
      const retry = await screen.findByRole("button", { name: next }, WAIT);
      const change = () => userEvent.click(screen.getByRole("radio", { name: "Codex capture" }));
      if (stage === "skip" || stage === "retry" || stage === "failed before") await change();
      let reply!: () => void;
      vi.mocked(listMine).mockImplementationOnce(
        () =>
          new Promise((resolve) => {
            reply = () =>
              resolve(
                stage === "repeat"
                  ? ROWS
                  : skip
                    ? [row("ns-a", { role: "viewer" }), row("other-admin")]
                    : [...ROWS, row("weekly-review")],
              );
          }),
      );
      await userEvent.click(retry);
      await waitFor(() => expect(listMine).toHaveBeenCalledTimes(3), WAIT);
      if (stage === "during" || stage === "failed during") await change();
      if (failed) expect(screen.queryByRole("list", { name: "Search order" })).toBeNull();
      expect(screen.getByRole("button", { name: /Create token/ })).toBeDisabled();
      await act(async () => reply());
      if (stage === "repeat") {
        expect(await screen.findByRole("button", { name: next }, WAIT)).toBeEnabled();
        expect(box()).toBeChecked();
        expect(screen.getByRole("button", { name: /Create token/ })).toBeDisabled();
        vi.mocked(listMine).mockResolvedValueOnce([...ROWS, row("weekly-review")]);
        await userEvent.click(screen.getByRole("button", { name: next }));
        expect(await screen.findByRole("checkbox", { name: "Read weekly-review" }, WAIT)).toBeChecked();
        expect((await create()).namespaces).toEqual([
          { namespace: "ns-a", role: "admin" },
          { namespace: "weekly-review", role: "admin" },
        ]);
      } else {
        if (skip) {
          expect(screen.queryByRole("checkbox", { name: "Read ns-a" })).toBeNull();
          expect(screen.getByRole("button", { name: /Create token/ })).toBeDisabled();
          await userEvent.click(screen.getByRole("checkbox", { name: "Read other-admin" }));
        } else {
          expect(box()).toBeChecked();
          expect(screen.getByRole("checkbox", { name: "Read weekly-review" })).not.toBeChecked();
        }
        const target = skip ? "other-admin" : "ns-a";
        expect(await create()).toMatchObject({
          namespaces: [{ namespace: target, role: "writer" }],
          saves_to: target,
          capture_origin: "codex",
        });
      }
      expect(registerNamespace).toHaveBeenCalledTimes(1);
    },
  );

  it("does not wait for a personal grant when the name already existed", async () => {
    vi.mocked(registerNamespace).mockResolvedValueOnce({
      registered: true,
      created: false,
      namespace: "project",
      updated_at: "",
    });
    render(<Setup />);
    await createNamespaceNamed("project");
    await waitFor(
      () =>
        expect(toast).toHaveBeenCalledWith("project already exists: its settings were changed", "info", {
          stays: true,
        }),
      WAIT,
    );
    expect(screen.queryByRole("button", { name: "Retry loading namespaces" })).toBeNull();
    expect(screen.queryByRole("checkbox", { name: "Read project" })).toBeNull();
    await userEvent.type(screen.getByLabelText("New namespace name"), "nightly-bot");
    expect(screen.getByRole("button", { name: "Create namespace" })).toBeEnabled();
  });

  it("retries only the membership read after registering a namespace", async () => {
    render(<Setup />);
    await userEvent.click(await screen.findByRole("radio", { name: "Standard token" }, WAIT));
    await userEvent.click(screen.getByRole("radio", { name: "Only what you choose" }));
    await screen.findByRole("checkbox", { name: "Read ns-a" }, WAIT);
    await userEvent.type(screen.getByLabelText("New namespace name"), "weekly-review");
    vi.mocked(listMine).mockRejectedValueOnce(new Error("down"));
    await userEvent.click(screen.getByRole("button", { name: "Create namespace" }));
    const retry = await screen.findByRole("button", { name: "Retry loading namespaces" }, WAIT);
    expect(screen.getByText(/Could not load your namespaces/)).toHaveTextContent("Created weekly-review");
    expect(screen.getByRole("button", { name: /Create token/ })).toBeDisabled();
    expect(toastError).not.toHaveBeenCalled();
    vi.mocked(listMine).mockResolvedValue([...ROWS, row("weekly-review")]);
    await userEvent.click(retry);
    expect(await screen.findByRole("checkbox", { name: "Read weekly-review" }, WAIT)).toBeChecked();
    expect(registerNamespace).toHaveBeenCalledTimes(1);
    expect(screen.getByRole("button", { name: /Create token/ })).toBeEnabled();
    expect(createToken).not.toHaveBeenCalled();
  });

  it("shows the server's retry delay and request id when loading namespaces", async () => {
    vi.mocked(listMine).mockRejectedValueOnce(
      new ApiError({
        status: 429,
        code: "RATE_LIMITED",
        message: "Too many requests",
        retryAfter: 30,
        requestId: "request-47",
      }),
    );
    render(<Setup />);
    const failure = await screen.findByText(/Could not load your namespaces/, undefined, WAIT);
    expect(failure).toHaveTextContent("Too many requests");
    expect(failure).toHaveTextContent("Try again in 30 s.");
    expect(failure).toHaveTextContent("Request id request-47");
    expect(failure).not.toHaveTextContent("Check your connection");
    await userEvent.click(screen.getByRole("button", { name: "Retry loading namespaces" }));
    await waitFor(() => expect(failure).not.toBeInTheDocument(), WAIT);
    expect(createToken).not.toHaveBeenCalled();
  });

  it.each(["empty", "pending"])("keeps the creation field when retry finds no usable grants (%s)", async (kind) => {
    vi.mocked(listMine).mockRejectedValue(new Error("down"));
    render(<Setup />);
    const retry = await screen.findByRole("button", { name: "Retry loading namespaces" }, WAIT);
    await userEvent.click(screen.getByRole("radio", { name: "Standard token" }));
    await userEvent.click(screen.getByRole("radio", { name: "Only what you choose" }));
    const input = screen.getByLabelText("New namespace name");
    await userEvent.type(input, "nightly-bot");
    vi.mocked(listMine).mockResolvedValue(kind === "pending" ? [row("pending", { status: "pending" })] : []);
    await userEvent.click(retry);
    await waitFor(() => expect(screen.queryByTestId("token-saves-loading")).toBeNull(), WAIT);
    expect(input).toHaveFocus();
    expect(input).toHaveValue("nightly-bot");
    expect(screen.getByRole("button", { name: "Create namespace" })).toBeEnabled();
    expect(screen.getByRole("button", { name: /Create token/ })).toBeDisabled();
    expect(registerNamespace).not.toHaveBeenCalled();
  });

  it("waits for a fresh membership read on retry without discarding the token name", async () => {
    vi.mocked(listMine).mockRejectedValue(new Error("down"));
    render(<Setup />);
    expect(await screen.findByText(/Could not load your namespaces/, undefined, WAIT)).toHaveTextContent(
      "Check your connection",
    );
    expect(screen.getByTestId("token-saves-loading")).toHaveTextContent("Unknown");
    await userEvent.click(screen.getByRole("radio", { name: "Standard token" }));
    const create = screen.getByRole("button", { name: /Create token/ });
    expect(create).toBeDisabled();
    const name = screen.getByRole("textbox", { name: "Name" });
    await userEvent.type(name, "weekly-review");
    let answer!: (rows: MyNamespaceEntry[]) => void;
    vi.mocked(listMine).mockImplementationOnce(() => new Promise((resolve) => (answer = resolve)));
    await userEvent.click(screen.getByRole("button", { name: "Retry loading namespaces" }));
    expect(document.getElementById("new-token-title")).toHaveFocus();
    expect(create).toBeDisabled();
    expect(createToken).not.toHaveBeenCalled();
    await act(async () => answer(ROWS));
    await waitFor(() => expect(create).toBeEnabled());
    expect(name).toHaveValue("weekly-review");
    expect(screen.queryByText(/Could not load your namespaces/)).not.toBeInTheDocument();
  });

  it("a read-only list token says so, and a script gets the export line and the Python snippet", async () => {
    vi.mocked(createToken).mockResolvedValueOnce(
      created({
        namespaces: ["ns-c"],
        ns_roles: { "ns-c": "viewer" },
        reads_everything: false,
        saves_to: "ns-c",
      }),
    );
    render(<Setup />);
    await waitFor(() => expect(savesTo()).toHaveTextContent(/^ns-a/), WAIT);
    await create();
    expect(await screen.findByTestId("minted-token-scope", undefined, WAIT)).toHaveTextContent(
      "Reads only ns-c. Read-only; calls that name no namespace read ns-c.",
    );
    // A token for only some namespaces opens on the script setup.
    expect(screen.getByLabelText(/^Connect/)).toHaveTextContent("A script");
    expect(screen.getByText('export LOOM_API_KEY="tok-1"')).toBeInTheDocument();
    expect(screen.getByText(/namespace="ns-c"/)).toBeInTheDocument();
    await pickOption(/^Connect/, /^Cursor$/);
    expect(localStorage.getItem("loom_last_mcp_client_v1")).toBe("cursor");
  });

  it("a script for a list token that saves nowhere reads its first memory namespace", async () => {
    vi.mocked(createToken).mockResolvedValueOnce(
      created({
        namespaces: ["code-secret", "ns-c"],
        ns_roles: { "code-secret": "viewer", "ns-c": "viewer" },
        reads_everything: false,
        saves_to: "",
      }),
    );
    render(<Setup />);
    await waitFor(() => expect(savesTo()).toHaveTextContent(/^ns-a/), WAIT);
    await create();
    expect(await screen.findByText(/namespace="ns-c"/, undefined, WAIT)).toBeInTheDocument();
  });

  it("a token that reads everything with a viewer role of its own is read-only", async () => {
    vi.mocked(createToken).mockResolvedValueOnce(created({ roles: ["viewer"] }));
    render(<Setup />);
    await waitFor(() => expect(savesTo()).toHaveTextContent(/^ns-a/), WAIT);
    await create();
    expect(await screen.findByTestId("minted-token-scope", undefined, WAIT)).toHaveTextContent(
      "Read-only; calls that name no namespace read ns-a.",
    );
  });

  it("a token that reads everything of someone who writes nowhere is read-only", async () => {
    const viewerRows = ROWS.map((r) => ({ ...r, role: "viewer" as const }));
    vi.mocked(listMine).mockResolvedValue(viewerRows);
    useStore.setState({ myNamespaces: viewerRows });
    vi.mocked(createToken).mockResolvedValueOnce(created({ namespaces: ["*"], saves_to: "ns-a" }));
    render(<Setup />);
    const nowhere = await screen.findByTestId("token-saves-nowhere", undefined, WAIT);
    expect(nowhere).toHaveTextContent("Nowhere: this token only reads.");
    expect(nowhere).toHaveTextContent("You cannot write to any namespace.");
    expect((await create()).namespaces).toEqual(["*"]);
    expect(await screen.findByTestId("minted-token-scope", undefined, WAIT)).toHaveTextContent(
      "Read-only; calls that name no namespace read ns-a.",
    );
  });

  it("everything: one who writes only a collection gets a read-only token, its default named as read", async () => {
    // Viewer on ns-a, writer on a collection: a `*` claim names no collection, so the token
    // reads and writes none.
    const rows = [row("ns-a", { role: "viewer" }), row("col-team", { role: "writer" })];
    vi.mocked(listMine).mockResolvedValue(rows);
    useStore.setState({ myNamespaces: rows });
    vi.mocked(createToken).mockResolvedValueOnce(created({ namespaces: ["*"], saves_to: "ns-a" }));
    render(<Setup />);
    const nowhere = await screen.findByTestId("token-saves-nowhere", undefined, WAIT);
    expect(nowhere).toHaveTextContent("Nowhere: this token only reads.");
    await create();
    expect(await screen.findByTestId("minted-token-scope", undefined, WAIT)).toHaveTextContent(
      "Read-only; calls that name no namespace read ns-a.",
    );
  });

  it("names a list token's read default as read when it writes only a collection", async () => {
    const rows = [row("ns-c", { role: "viewer" }), row("col-team", { role: "writer" })];
    vi.mocked(listMine).mockResolvedValue(rows);
    useStore.setState({ myNamespaces: rows });
    vi.mocked(createToken).mockResolvedValueOnce(
      created({
        namespaces: ["ns-c", "col-team"],
        ns_roles: { "ns-c": "viewer", "col-team": "writer" },
        roles: [],
        reads_everything: false,
        saves_to: "ns-c",
      }),
    );
    render(<Setup />);
    await userEvent.click(await screen.findByRole("radio", { name: "Only what you choose" }, WAIT));
    await userEvent.click(await screen.findByRole("checkbox", { name: "Read ns-c" }, WAIT));
    await userEvent.click(screen.getByRole("checkbox", { name: "Read the collection col-team" }));
    expect(screen.getByTestId("token-saves-nowhere")).toHaveTextContent(
      "Nowhere by default: a call names where it saves.",
    );
    expect(await create()).not.toHaveProperty("saves_to");
    expect(await screen.findByTestId("minted-token-scope", undefined, WAIT)).toHaveTextContent(
      "Nowhere by default; calls that name no namespace read ns-c.",
    );
  });

  it("the token list says nothing it cannot know while your namespaces load", async () => {
    useStore.setState({ myNamespaces: null });
    vi.mocked(listMine).mockImplementation(() => new Promise(() => undefined));
    vi.mocked(listTokens).mockResolvedValue([
      {
        name: "bot",
        sa_subject: "sa:bot",
        namespaces: ["ns-a"],
        roles: ["writer"],
        ns_roles: { "ns-a": "writer" },
        saves_to: "ns-a",
        yours: true,
        ttl_days: 90,
        created_by: "me",
        created_at: null,
        expires_at: null,
        revoked_at: null,
        revoked_by: "",
      },
    ]);
    try {
      render(<Setup />);
      expect(
        await screen.findByText(/reads only ns-a \(writer\) · saves to ns-a/, undefined, WAIT),
      ).toBeInTheDocument();
      expect(screen.queryByText(/read-only now/)).toBeNull();
    } finally {
      vi.mocked(listTokens).mockResolvedValue([]);
      vi.mocked(listMine).mockResolvedValue(ROWS);
    }
  });

  it("says when calls must name a namespace, and when it cannot say where it saves", async () => {
    vi.mocked(createToken).mockResolvedValueOnce(created({ saves_to: "" }));
    render(<Setup />);
    await waitFor(() => expect(savesTo()).toHaveTextContent(/^ns-a/), WAIT);
    await create();
    expect(await screen.findByTestId("minted-token-scope", undefined, WAIT)).toHaveTextContent(
      "Each call must name a namespace.",
    );
  });

  it("everything: reads no collection, and says how a token reads one", async () => {
    const rows = [...ROWS, row("col-r", { role: "writer", kind: "collection", title: "Research" })];
    vi.mocked(listMine).mockResolvedValue(rows);
    useStore.setState({ myNamespaces: rows });
    render(<Setup />);
    expect(
      await screen.findByText(
        "Every namespace and repository you are a member of, including ones you join later. It reads and writes where you do. It administers only the namespaces you hold an admin grant on, and only if you are an org admin; to let it administer a namespace, pick that namespace with Admin under Only what you choose.",
        undefined,
        WAIT,
      ),
    ).toBeInTheDocument();
    const scope = await screen.findByTestId("token-read-scope", undefined, WAIT);
    expect(scope).not.toHaveTextContent(/col-r|Research/);
    expect(await screen.findByTestId("token-read-scope-collections", undefined, WAIT)).toHaveTextContent(
      "This token reads no collection. To include a shared collection, pick “Only what you choose” and tick it.",
    );
  });

  it("only what you choose: one of two look-alike collections, ticked alone, keeps its name in the order and the result", async () => {
    const mine = [
      ...ROWS,
      row("col-a", { role: "writer", kind: "collection", title: "Research" }),
      row("col-b", { role: "writer", kind: "collection", title: "research " }),
    ];
    vi.mocked(listMine).mockResolvedValue(mine);
    vi.mocked(listCollections).mockResolvedValue({
      collections: [
        { namespace: "col-a", parent: "", personal: false, role: "writer", title: "Research" },
        { namespace: "col-b", parent: "", personal: false, role: "writer", title: "research " },
      ],
      next_cursor: null,
    });
    useStore.setState({ myNamespaces: mine });
    render(<Setup />);
    await userEvent.click(await screen.findByRole("radio", { name: "Only what you choose" }, WAIT));
    await userEvent.click(await screen.findByRole("checkbox", { name: "Read the collection Research (col-a)" }, WAIT));
    const order = within(screen.getByRole("list", { name: "Search order" }));
    expect(order.getAllByRole("listitem")[0]).toHaveTextContent(/^1Research \(col-a\)/);
    vi.mocked(createToken).mockResolvedValueOnce(
      created({ namespaces: ["col-a"], reads_everything: false, saves_to: null }),
    );
    await create();
    expect(await screen.findByTestId("minted-token-scope", undefined, WAIT)).toHaveTextContent(
      /^Reads only the collection Research \(col-a\)\./,
    );
  });

  it("only what you choose: two collections that look alike differ by name in the form, the search order and the result", async () => {
    const mine = [
      ...ROWS,
      // Both at the top, so their places match too; one title differs only in case and spacing.
      row("col-a", { role: "writer", kind: "collection", title: "Research" }),
      row("col-b", { role: "writer", kind: "collection", title: "research " }),
    ];
    vi.mocked(listMine).mockResolvedValue(mine);
    vi.mocked(listCollections).mockResolvedValue({
      collections: [
        { namespace: "col-a", parent: "", personal: false, role: "writer", title: "Research" },
        { namespace: "col-b", parent: "", personal: false, role: "writer", title: "research " },
      ],
      next_cursor: null,
    });
    useStore.setState({ myNamespaces: mine });
    render(<Setup />);
    await userEvent.click(await screen.findByRole("radio", { name: "Only what you choose" }, WAIT));
    const a = await screen.findByRole("checkbox", { name: "Read the collection Research (col-a)" }, WAIT);
    const b = screen.getByRole("checkbox", { name: /^Read the collection research\s+\(col-b\)$/ });
    await userEvent.click(a);
    await userEvent.click(b);
    const order = within(screen.getByRole("list", { name: "Search order" }));
    expect(order.getByRole("button", { name: "Move Research (col-a) down" })).toBeInTheDocument();
    expect(order.getByRole("button", { name: /^Move research\s+\(col-b\) up$/ })).toBeInTheDocument();
    // The result names them the same way.
    vi.mocked(createToken).mockResolvedValueOnce(
      created({ namespaces: ["col-a", "col-b"], reads_everything: false, saves_to: null }),
    );
    await create();
    expect(await screen.findByTestId("minted-token-scope", undefined, WAIT)).toHaveTextContent(
      /1\. the collection Research \(col-a\), 2\. the collection research\s+\(col-b\)\./,
    );
  });

  it("only what you choose: a collection is offered under Collections by its title and place, and sends its name", async () => {
    const mine = [...ROWS, row("col-r", { role: "writer", kind: "collection", title: "Research" })];
    vi.mocked(listMine).mockResolvedValue(mine);
    vi.mocked(listCollections).mockResolvedValue({
      collections: [
        { namespace: "col-lib", parent: "", personal: false, role: "viewer", title: "Papers" },
        { namespace: "col-r", parent: "col-lib", personal: false, role: "writer", title: "Research" },
        // Read through its parent, with no grant of its own: the mint would refuse it.
        { namespace: "col-inherited", parent: "col-lib", personal: false, role: "viewer", title: "Inherited" },
      ],
      next_cursor: null,
    });
    useStore.setState({ myNamespaces: mine });
    render(<Setup />);
    await userEvent.click(await screen.findByRole("radio", { name: "Only what you choose" }, WAIT));
    const box = await screen.findByRole("checkbox", { name: "Read the collection Research" }, WAIT);
    const group = screen.getByText("Collections", { selector: ".section-label" }).parentElement as HTMLElement;
    expect(within(group).getByText("Research")).toBeInTheDocument();
    // Its place is where it sits, its own title shown once, beside it.
    await waitFor(() => expect(group).toHaveTextContent("Documents / Papers"), WAIT);
    // The place describes the checkbox, so two collections of one title differ by ear too.
    expect(box).toHaveAccessibleDescription("Documents / Papers");
    expect(within(group).getAllByText(/Research/)).toHaveLength(1);
    // Never under the namespaces, never by its address, and none it reads only through a parent.
    expect(screen.queryByRole("checkbox", { name: "Read col-r" })).toBeNull();
    expect(screen.queryByText("col-r")).toBeNull();
    expect(screen.queryByRole("checkbox", { name: /Inherited|col-inherited/ })).toBeNull();
    // Its address is in a tooltip the keyboard reaches: the title is the next tab stop.
    box.focus();
    await userEvent.tab();
    expect(document.activeElement).toHaveTextContent("Research");
    // Its ring is drawn whole and its place stays visible with a long title: focus-rings.spec.ts.
    expect(await screen.findByRole("tooltip")).toHaveTextContent("col-r");
    await userEvent.click(box);
    await userEvent.click(screen.getByRole("checkbox", { name: "Read ns-a" }));
    // In the search order it is a row of its own, named by its title alone.
    const order = within(screen.getByRole("list", { name: "Search order" }));
    expect(order.getAllByRole("listitem")[0]).toHaveTextContent(/^1Research/);
    expect(order.queryByText(/col-r|the collection/)).toBeNull();
    expect(order.getByRole("button", { name: /^Role on Research/ })).toBeInTheDocument();
    await userEvent.click(order.getByRole("button", { name: "Move Research down" }));
    expect(screen.getByRole("status")).toHaveTextContent("Research moved to 2 of 2");
    expect((await create()).namespaces).toEqual([
      { namespace: "ns-a", role: "admin" },
      { namespace: "col-r", role: "writer" },
    ]);
  });

  it("the token list names a collection by its title", async () => {
    const mine = [row("team"), row("col-r", { role: "viewer", kind: "collection", title: "Research" })];
    vi.mocked(listMine).mockResolvedValue(mine);
    useStore.setState({ myNamespaces: mine });
    vi.mocked(listTokens).mockResolvedValue([
      {
        name: "bot",
        sa_subject: "sa:bot",
        namespaces: ["col-r", "team"],
        roles: [],
        ns_roles: { "col-r": "viewer", team: "viewer" },
        saves_to: undefined,
        yours: true,
        ttl_days: 90,
        created_by: "me",
        created_at: null,
        expires_at: null,
        revoked_at: null,
        revoked_by: "",
      },
    ]);
    try {
      render(<Setup />);
      expect(
        await screen.findByText(/reads only the collection Research, team \(viewer\)/, undefined, WAIT),
      ).toBeInTheDocument();
    } finally {
      vi.mocked(listTokens).mockResolvedValue([]);
    }
  });

  it("the token list tells two collections of one title apart by their names", async () => {
    const mine = [
      row("col-a", { role: "viewer", kind: "collection", title: "Research" }),
      row("col-b", { role: "viewer", kind: "collection", title: "Research" }),
    ];
    vi.mocked(listMine).mockResolvedValue(mine);
    vi.mocked(listCollections).mockResolvedValue({
      collections: [
        { namespace: "col-legal", parent: "", personal: false, role: "viewer", title: "Legal" },
        { namespace: "col-a", parent: "", personal: false, role: "viewer", title: "Research" },
        { namespace: "col-b", parent: "col-legal", personal: false, role: "viewer", title: "Research" },
      ],
      next_cursor: null,
    });
    useStore.setState({ myNamespaces: mine });
    vi.mocked(listTokens).mockResolvedValue([
      {
        name: "bot",
        sa_subject: "sa:bot",
        namespaces: ["col-a", "col-b"],
        roles: [],
        ns_roles: { "col-a": "viewer", "col-b": "viewer" },
        saves_to: undefined,
        yours: true,
        ttl_days: 90,
        created_by: "me",
        created_at: null,
        expires_at: null,
        revoked_at: null,
        revoked_by: "",
      },
    ]);
    try {
      render(<Setup />);
      expect(
        await screen.findByText(
          /reads only the collection Research \(col-a\), the collection Research \(col-b\) \(viewer\)/,
          undefined,
          WAIT,
        ),
      ).toBeInTheDocument();
    } finally {
      vi.mocked(listTokens).mockResolvedValue([]);
    }
  });

  it("everything: a writer only on a tracker record reads, in the form, the result and the list", async () => {
    const rows = [row("ns-a", { role: "viewer" }), row("tracker-x", { role: "writer", kind: "qa" })];
    vi.mocked(listMine).mockResolvedValue(rows);
    useStore.setState({ myNamespaces: rows });
    // No token yet, so the form is open; the one created is then listed.
    vi.mocked(listTokens)
      .mockResolvedValueOnce([])
      .mockResolvedValue([
        {
          name: "bot",
          sa_subject: "sa:bot",
          namespaces: ["*"],
          roles: ["writer"],
          ns_roles: {},
          saves_to: undefined,
          yours: true,
          ttl_days: 90,
          created_by: "me",
          created_at: null,
          expires_at: null,
          revoked_at: null,
          revoked_by: "",
        },
      ]);
    vi.mocked(createToken).mockResolvedValueOnce(created({ namespaces: ["*"], saves_to: "ns-a" }));
    try {
      render(<Setup />);
      const nowhere = await screen.findByTestId("token-saves-nowhere", undefined, WAIT);
      expect(nowhere).toHaveTextContent("Nowhere: this token only reads.");
      await create();
      expect(await screen.findByTestId("minted-token-scope", undefined, WAIT)).toHaveTextContent(
        "Read-only; calls that name no namespace read ns-a.",
      );
      expect(
        await screen.findByText(/reads everything you belong to · read-only/, undefined, WAIT),
      ).toBeInTheDocument();
    } finally {
      vi.mocked(listTokens).mockResolvedValue([]);
    }
  }, 20_000);

  it("everything: a member of a collection is told, in the result and the list, that the token reads none", async () => {
    const rows = [
      row("ns-a", { role: "writer" }),
      row("col-r", { role: "viewer", kind: "collection", title: "Research" }),
    ];
    vi.mocked(listMine).mockResolvedValue(rows);
    useStore.setState({ myNamespaces: rows });
    const token = {
      name: "bot",
      sa_subject: "sa:bot",
      namespaces: ["*"],
      roles: ["writer"],
      ns_roles: {},
      saves_to: undefined,
      yours: true,
      ttl_days: 90,
      created_by: "me",
      created_at: null,
      expires_at: null,
      revoked_at: null,
      revoked_by: "",
    };
    vi.mocked(listTokens).mockResolvedValueOnce([]).mockResolvedValue([token]);
    vi.mocked(createToken).mockResolvedValueOnce(created({ namespaces: ["*"], saves_to: "ns-a" }));
    try {
      render(<Setup />);
      expect(await screen.findByTestId("token-read-scope-collections", undefined, WAIT)).toBeInTheDocument();
      await create();
      expect(await screen.findByTestId("minted-token-scope", undefined, WAIT)).toHaveTextContent(
        /^Reads everything you belong to, including namespaces you join later, but no collection\./,
      );
      expect(
        await screen.findByText(/reads everything you belong to, but no collection · /, undefined, WAIT),
      ).toBeInTheDocument();
    } finally {
      vi.mocked(listTokens).mockResolvedValue([]);
    }
  }, 20_000);

  it("only what you choose: an account that holds only collections gets no empty Namespaces list", async () => {
    const rows = [row("col-r", { role: "writer", kind: "collection", title: "Research" })];
    vi.mocked(listMine).mockResolvedValue(rows);
    vi.mocked(listCodeRepos).mockResolvedValue([]);
    useStore.setState({ myNamespaces: rows });
    render(<Setup />);
    await userEvent.click(await screen.findByRole("radio", { name: "Only what you choose" }, WAIT));
    await screen.findByRole("checkbox", { name: "Read the collection Research" }, WAIT);
    const reads = screen.getByRole("group", { name: "What this token reads" });
    expect(within(reads).queryByText("Namespaces", { selector: ".section-label" })).toBeNull();
    expect(reads.querySelectorAll(".divide-y")).toHaveLength(1);
  });

  it("everything: says nothing of collections to someone who reads none, and does to one who reads one through a group", async () => {
    vi.mocked(listMine).mockResolvedValue(ROWS);
    useStore.setState({ myNamespaces: ROWS });
    vi.mocked(listCollections).mockResolvedValue({ collections: [], next_cursor: null });
    const first = render(<Setup />);
    await screen.findByTestId("token-read-scope", undefined, WAIT);
    // Never drawn for someone who reads none: not while the collection read is out, nor
    // once its answer (none) is drawn.
    await waitFor(() => expect(listCollections).toHaveBeenCalled());
    await act(async () => {
      await new Promise((r) => setTimeout(r, 0));
    });
    expect(screen.queryByTestId("token-read-scope-collections")).toBeNull();
    first.unmount();
    // Reached through a group: no list_mine row, but collection.list names it.
    invalidateShared();
    vi.mocked(listCollections).mockResolvedValue({
      collections: [{ namespace: "col-team", parent: "", personal: false, role: "viewer", title: "Team" }],
      next_cursor: null,
    });
    render(<Setup />);
    expect(await screen.findByTestId("token-read-scope-collections", undefined, WAIT)).toHaveTextContent(
      /^This token reads no collection\.$/,
    );
  });

  it("everything: says nothing of collections to one who reaches a collection only through its creator", async () => {
    // A client token's rows read through its creator: the collection gate admits none of them.
    const rows = [...ROWS, row("col-team", { role: "writer", kind: "collection", inherited: true })];
    vi.mocked(listMine).mockResolvedValue(rows);
    useStore.setState({ myNamespaces: rows });
    render(<Setup />);
    await screen.findByTestId("token-read-scope", undefined, WAIT);
    await waitFor(() => expect(listCollections).toHaveBeenCalled());
    await act(async () => {
      await new Promise((r) => setTimeout(r, 0));
    });
    expect(screen.queryByTestId("token-read-scope-collections")).toBeNull();
  });

  it("tokens page form preselects no credential type and blocks create", async () => {
    render(<Setup />);
    await waitFor(() => expect(savesTo()).toHaveTextContent(/^ns-a/), WAIT);
    const types = CREDENTIAL_TYPES.map((name) => screen.getByRole("radio", { name }));
    expect(types.map((r) => r.getAttribute("aria-checked"))).toEqual(["false", "false", "false", "false"]);
    expect(screen.getByText("Pick what this token is for.")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /Create token/ })).toBeDisabled();
    // The option says its writes are an agent's for document review (FR-46, FR-47).
    expect(screen.getByText(docsText("ui.review.tokens_hint"))).toBeInTheDocument();
    await userEvent.click(screen.getByRole("radio", { name: "My coding agent (acts as you)" }));
    expect(screen.queryByText("Pick what this token is for.")).toBeNull();
    // A "My coding agent" token keeps both reach choices and sends no capture origin; it
    // searches your connected accounts live unless you turn that off.
    expect(screen.getByRole("radio", { name: "Everything you belong to" })).toBeChecked();
    expect(screen.getByRole("checkbox", { name: "Search my connected accounts live" })).toBeChecked();
    expect(await create()).toEqual({
      name: undefined,
      namespaces: ["ns-a", "*"],
      ttl_days: 90,
      personal: true,
      live_accounts: true,
    });
  });

  it("a My coding agent token's live search of your accounts can be turned off", async () => {
    render(<Setup />);
    await waitFor(() => expect(savesTo()).toHaveTextContent(/^ns-a/), WAIT);
    // Only a token that acts as you offers it.
    await userEvent.click(screen.getByRole("radio", { name: "Standard token" }));
    expect(screen.queryByRole("checkbox", { name: "Search my connected accounts live" })).toBeNull();
    await userEvent.click(screen.getByRole("radio", { name: "My coding agent (acts as you)" }));
    const live = screen.getByRole("checkbox", { name: "Search my connected accounts live" });
    expect(live).toHaveAccessibleDescription(
      "It searches the accounts you connected and the live sources that read as a person, as you. Off, it reads neither.",
    );
    await userEvent.click(live);
    expect(live).not.toBeChecked();
    expect(await create()).toMatchObject({ personal: true, live_accounts: false });
  });

  it("a My coding agent token made by a server still being upgraded says it does not search your accounts live", async () => {
    // The previous build's answer has no `live_accounts`: its token carries no claim.
    vi.mocked(createToken).mockResolvedValueOnce(created({ personal: true }));
    render(<Setup />);
    await waitFor(() => expect(savesTo()).toHaveTextContent(/^ns-a/), WAIT);
    await userEvent.click(screen.getByRole("radio", { name: "My coding agent (acts as you)" }));
    await create();
    const dialog = await screen.findByRole("dialog", { name: "Token created" }, WAIT);
    expect(
      within(dialog).getByText(
        "This token does not search your connected accounts live: the server that made it is still being upgraded. Make another one later to turn it on.",
      ),
    ).toBeInTheDocument();
    cleanup();
    vi.mocked(createToken).mockClear();
    vi.mocked(createToken).mockResolvedValueOnce(created({ personal: true, live_accounts: true }));
    render(<Setup />);
    await waitFor(() => expect(savesTo()).toHaveTextContent(/^ns-a/), WAIT);
    await userEvent.click(screen.getByRole("radio", { name: "My coding agent (acts as you)" }));
    await create();
    const echoed = await screen.findByRole("dialog", { name: "Token created" }, WAIT);
    expect(within(echoed).queryByText(/does not search your connected accounts live/)).toBeNull();
  });

  it("connect form preselects my coding agent for a signed-in person", async () => {
    vi.mocked(createToken).mockResolvedValueOnce(
      created({ namespaces: ["ns-c"], ns_roles: { "ns-c": "viewer" }, reads_everything: false, personal: true }),
    );
    const issuing = vi.fn();
    render(<QuickConnect onMinting={issuing} onMinted={() => {}} onClose={() => {}} />);
    await userEvent.click(await screen.findByRole("button", { name: "Advanced setup" }, WAIT));
    await screen.findByRole("region", { name: "New token" }, WAIT);
    expect(screen.getByRole("radio", { name: "My coding agent (acts as you)" })).toBeChecked();
    expect(await create()).toMatchObject({ personal: true });
    expect(issuing.mock.calls).toEqual([[true], [false]]);
    // Its setup opens on Claude Code whatever it reads, with no Standard-token line.
    expect(await screen.findByLabelText(/^Connect/, undefined, WAIT)).toHaveTextContent("Claude Code");
    expect(screen.queryByTestId("standard-token-writes-as-itself")).toBeNull();
  });

  it.each([
    ["a service account", { is_service_account: true }],
    ["a delegated session", { delegated: true }],
  ])("standard preselected and my coding agent hidden for %s", async (_who, over) => {
    useStore.setState({ whoami: { ...admin, ...over } });
    vi.mocked(listMine).mockResolvedValue(rolesRead(row("ns-a", { token_role: "admin" })));
    render(<Setup />);
    await waitFor(() => expect(savesTo()).toHaveTextContent(/^ns-a/), WAIT);
    expect(screen.queryByRole("radio", { name: "My coding agent (acts as you)" })).toBeNull();
    expect(screen.getByRole("radio", { name: "Standard token" })).toBeChecked();
    cleanup();
    render(<QuickConnect onMinted={() => {}} onClose={() => {}} />);
    await userEvent.click(await screen.findByRole("button", { name: "Advanced setup" }, WAIT));
    await screen.findByRole("region", { name: "New token" }, WAIT);
    expect(screen.queryByRole("radio", { name: "My coding agent (acts as you)" })).toBeNull();
    expect(screen.getByRole("radio", { name: "Standard token" })).toBeChecked();
  });

  it("my coding agent needs a sign-in for a token opened from a link", async () => {
    // A token minted for the person and opened from a /me#token= link: no sign-in session.
    const payload = btoa(JSON.stringify({ sub: "alice", org: ORG })).replace(/=+$/, "");
    vi.mocked(storedToken).mockReturnValue(`h.${payload}.s`);
    render(<QuickConnect onMinted={() => {}} onClose={() => {}} />);
    await userEvent.click(await screen.findByRole("button", { name: "Advanced setup" }, WAIT));
    await screen.findByRole("region", { name: "New token" }, WAIT);
    const personal = screen.getByRole("radio", { name: "My coding agent (acts as you)" });
    expect(personal).toHaveAttribute("aria-disabled", "true");
    expect(personal).toHaveAccessibleDescription(
      "Sign out and sign in again, or run `loom login`, to connect your own agent; a token opened from a link cannot make one.",
    );
    expect(screen.getByRole("radio", { name: "Standard token" })).toBeChecked();
    // A sign-in session of the dashboard carries both claims and makes one.
    cleanup();
    const signedIn = btoa(JSON.stringify({ sub: "alice", org: ORG, sid: "s1", fps: true })).replace(/=+$/, "");
    vi.mocked(storedToken).mockReturnValue(`h.${signedIn}.s`);
    render(<QuickConnect onMinted={() => {}} onClose={() => {}} />);
    await userEvent.click(await screen.findByRole("button", { name: "Advanced setup" }, WAIT));
    await screen.findByRole("region", { name: "New token" }, WAIT);
    expect(screen.getByRole("radio", { name: "My coding agent (acts as you)" })).toBeChecked();
  });

  it("my coding agent hidden with auth off", async () => {
    vi.mocked(isAuthDisabled).mockReturnValue(true);
    render(<Setup />);
    await waitFor(() => expect(savesTo()).toHaveTextContent(/^ns-a/), WAIT);
    expect(screen.queryByRole("radio", { name: "My coding agent (acts as you)" })).toBeNull();
    expect(screen.getByRole("radio", { name: "Standard token" })).toBeChecked();
  });

  it("a standard token set up in a coding agent says it writes as itself", async () => {
    render(<Setup />);
    await waitFor(() => expect(savesTo()).toHaveTextContent(/^ns-a/), WAIT);
    expect(await create()).not.toHaveProperty("personal");
    await screen.findByRole("dialog", { name: "Token created" }, WAIT);
    expect(screen.getByTestId("standard-token-writes-as-itself")).toHaveTextContent(
      'This token writes as itself, not as you. For your own coding agent, create a "My coding agent" token.',
    );
    await pickOption(/^Connect/, /^A script/);
    expect(screen.queryByTestId("standard-token-writes-as-itself")).toBeNull();
  });

  it("in a checklist step, says a token was made and is done once its setup dialog closes", async () => {
    vi.mocked(createToken).mockResolvedValueOnce(created());
    const minted = vi.fn();
    const closed = vi.fn();
    render(<QuickConnect onMinted={minted} onClose={closed} />);
    await userEvent.click(await screen.findByRole("button", { name: "Advanced setup" }, WAIT));
    await screen.findByRole("region", { name: "New token" }, WAIT);
    await create();
    expect(minted).toHaveBeenCalledTimes(1);
    const dialog = await screen.findByRole("dialog", { name: "Token created" }, WAIT);
    expect(closed).not.toHaveBeenCalled();
    await userEvent.keyboard("{Escape}");
    await waitFor(() => expect(dialog).not.toBeInTheDocument(), WAIT);
    expect(closed).toHaveBeenCalledTimes(1);
  });

  it("in a checklist step, takes focus into its form and is closed by its Cancel", async () => {
    const onClose = vi.fn();
    render(<QuickConnect onMinted={() => {}} onClose={onClose} />);
    const form = await screen.findByRole("region", { name: "Agent access" }, WAIT);
    // Its title, not the Cancel that comes first; inside the step's h3 it is an h4.
    const title = within(form).getByRole("heading", { name: "Agent access", level: 4 });
    await waitFor(() => expect(title).toHaveFocus(), WAIT);
    await userEvent.click(within(form).getByRole("button", { name: "Cancel" }));
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  const openGuide = async () => {
    render(<QuickConnect onMinted={() => {}} onClose={() => {}} />);
    return screen.findByRole("button", { name: "Check tools and create token" }, WAIT);
  };
  const readTools = ["loom_memory_get", "loom_search"];
  const listing = (names: string[]) => ({ result: { tools: names.map((name) => ({ name })) } });
  const setupToken = (save = false) =>
    created({
      namespaces: ["ns-a"],
      roles: [],
      ns_roles: { "ns-a": save ? "writer" : "viewer" },
      reads_everything: false,
      saves_to: "ns-a",
      personal: true,
      live_accounts: false,
      mcp_url: window.location.origin + "/mcp",
    });

  it("connects one viewer without inheriting an earlier client, toolset or live account access", async () => {
    localStorage.setItem(TOOLSET_KEY, "coding+context");
    vi.mocked(post).mockResolvedValueOnce(listing(readTools));
    vi.mocked(createToken).mockResolvedValueOnce(setupToken());
    const button = await openGuide();
    expect(screen.getByRole("radio", { name: "Read only" })).toBeChecked();
    expect(screen.queryByRole("radio", { name: "Client default" })).toBeNull();
    expect(await axeViolations(screen.getByRole("region", { name: "Agent access" }))).toEqual([]);
    await userEvent.click(button);
    const dialog = await screen.findByRole("dialog", { name: "Connect your agent" }, WAIT);
    expect(post).toHaveBeenCalledWith(
      "/mcp?toolset=recall&schema_profile=compact&connect=notes",
      expect.objectContaining({ method: "tools/list" }),
      expect.anything(),
    );
    expect(createToken).toHaveBeenCalledWith({
      personal: true,
      live_accounts: false,
      ttl_days: 90,
      namespaces: [{ namespace: "ns-a", role: "viewer" }],
    });
    const command = within(dialog).getByText(/^\(read -rs LOOM_CLAUDE_SETUP_TOKEN .*claude mcp add/);
    expect(command).toHaveTextContent("toolset=recall");
    expect(command).not.toHaveTextContent("LOOM_TEAM_MCP_TOKEN");
    expect(dialog.textContent).not.toContain("mcpServers");
    expect(dialog.textContent).not.toContain("plugin install");
    expect(await axeViolations(dialog)).toEqual([]);
  });

  it("uses the checked origin even when the public address differs and the server cannot confirm the home", async () => {
    vi.mocked(post).mockResolvedValueOnce(listing(readTools));
    vi.mocked(createToken).mockResolvedValueOnce({
      ...setupToken(),
      mcp_url: "https://public.example/mcp",
      saves_to: null,
    });
    await userEvent.click(await openGuide());
    const dialog = await screen.findByRole("dialog", { name: "Connect your agent" }, WAIT);
    expect(dialog).toHaveTextContent("could not confirm the default space");
    expect(dialog).toHaveTextContent(window.location.origin + "/mcp");
    expect(dialog.textContent).not.toContain("public.example");
  });

  it("updates the Settings badge after a guided token's first call", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const token: TokenEntry = {
      ...setupToken(),
      saves_to: "ns-a",
      yours: true,
      ttl_days: 90,
      created_by: "me",
      revoked_at: null,
      revoked_by: "",
    };
    try {
      vi.mocked(listTokens).mockResolvedValueOnce([]).mockResolvedValue([token]);
      vi.mocked(createToken).mockResolvedValueOnce(setupToken());
      vi.mocked(post).mockResolvedValueOnce(listing(readTools));
      render(<Setup />);
      await userEvent.click(await screen.findByRole("button", { name: "Connect an agent" }, WAIT));
      await userEvent.click(await screen.findByRole("button", { name: "Check tools and create token" }, WAIT));
      await userEvent.click(await screen.findByRole("button", { name: "Done" }, WAIT));
      expect(await screen.findByText("Waiting…", undefined, WAIT)).toBeInTheDocument();
      vi.mocked(listTokens).mockResolvedValue([{ ...token, last_used_at: new Date().toISOString() }]);
      await act(async () => {
        await vi.advanceTimersByTimeAsync(15000);
      });
      expect(await screen.findByText("Connected", undefined, WAIT)).toBeInTheDocument();
    } finally {
      vi.useRealTimers();
      vi.mocked(listTokens).mockResolvedValue([]);
    }
  });

  it("a change of team resets saving and a viewer cannot request it", async () => {
    await openGuide();
    await userEvent.click(screen.getByRole("radio", { name: "Read and save" }));
    await pickOption(/^Team memory$/, /^ns-c$/);
    expect(screen.queryByRole("radio", { name: "Read and save" })).toBeNull();
    await pickOption(/^Team memory$/, /^ns-a$/);
    expect(screen.getByRole("radio", { name: "Read only" })).toBeChecked();
  });

  it("a server that substitutes its default listing gets no new token", async () => {
    vi.mocked(post).mockResolvedValueOnce(listing([...readTools, "loom_op"]));
    await userEvent.click(await openGuide());
    await waitFor(() => expect(toastError).toHaveBeenCalled(), WAIT);
    expect(createToken).not.toHaveBeenCalled();
  });

  it("withholds the setup when the issued token reaches more than requested", async () => {
    vi.mocked(post).mockResolvedValueOnce(listing(readTools));
    vi.mocked(createToken).mockResolvedValueOnce(created());
    await userEvent.click(await openGuide());
    const dialog = await screen.findByRole("dialog", { name: "Connect your agent" }, WAIT);
    expect(dialog).toHaveTextContent(/Revoke token-/);
    expect(dialog.textContent).not.toContain("tok-1");
  });

  it("a Codex writer gets only the selected team and a read-only repository", async () => {
    const names = [
      ...readTools,
      "loom_memory_set",
      "loom_memory_update",
      "loom_code_search",
      "loom_code_read",
      "loom_code_symbol",
      "loom_code_grep",
      "loom_code_callers",
      "loom_code_impact",
    ];
    vi.mocked(post).mockResolvedValueOnce(listing(names));
    vi.mocked(createToken).mockResolvedValueOnce({
      ...setupToken(true),
      namespaces: ["ns-a", "code-x"],
      ns_roles: { "ns-a": "writer", "code-x": "viewer" },
    });
    const button = await openGuide();
    await pickOption(/^Agent$/, /^Codex$/);
    await pickOption(/^Repository$/, /code-x/);
    await userEvent.click(screen.getByRole("radio", { name: "Read and save" }));
    await userEvent.click(button);
    const dialog = await screen.findByRole("dialog", { name: "Connect your agent" }, WAIT);
    expect(createToken).toHaveBeenCalledWith(
      expect.objectContaining({
        saves_to: "ns-a",
        namespaces: [
          { namespace: "ns-a", role: "writer" },
          { namespace: "code-x", role: "viewer" },
        ],
        include_bound_trackers: false,
      }),
    );
    expect(dialog).toHaveTextContent("codex mcp add");
    expect(dialog).toHaveTextContent("[mcp_servers.loom.tools.loom_code_read]");
    expect(dialog).not.toHaveTextContent("loom_code_rename_plan");
    expect(dialog).toHaveTextContent("toolset=recall&schema_profile=compact&connect=project-save");
    const command = within(dialog).getByText(/^read -rs .*codex mcp add/);
    expect(command).not.toHaveTextContent("tok-1");
    expect(command).toHaveTextContent("--bearer-token-env-var LOOM_TEAM_MCP_TOKEN");
  });
});
