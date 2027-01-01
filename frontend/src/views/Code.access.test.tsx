/**
 * The Access tab's request and reader rows: each time is the list's one time format, a
 * page of waiting requests has no primary button per row (one primary per surface), and
 * an approval past a source's acknowledgement renews it in its own confirm.
 */
import { cleanup, fireEvent, render, screen, within } from "../test/rtl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { GrantEntry } from "../api";
import { toast } from "../components/Toast";
import { ApiError } from "../lib/errors";
import { resetNamespaceRoleCache } from "../lib/namespaceRole";
import { useStore } from "../lib/state";
import { AccessTab } from "./Code";

const grant = (subject: string, over: Partial<GrantEntry> = {}): GrantEntry => ({
  subject,
  role: "viewer",
  status: "active",
  granted_at: "2025-03-04 10:00:00",
  granted_by: "alice",
  ...over,
});

const listGrants = vi.fn();
const listMine = vi.fn();
const approveGrant = vi.fn();
const revokeGrant = vi.fn();
const removeCodeRepo = vi.fn();
const removeCodeRepoAll = vi.fn();
vi.mock("../api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../api")>();
  return {
    ...actual,
    listGrants: (...a: unknown[]) => listGrants(...a),
    listMine: (...a: unknown[]) => listMine(...a),
    approveGrant: (...a: unknown[]) => approveGrant(...a),
    revokeGrant: (...a: unknown[]) => revokeGrant(...a),
    removeCodeRepo: (...a: unknown[]) => removeCodeRepo(...a),
    removeCodeRepoAll: (...a: unknown[]) => removeCodeRepoAll(...a),
    getNamespace: async () => ({ namespace: "code-app", join_policy: "approval" }),
    codeIndexStatus: async () => ({ org_readable: false }),
  };
});
vi.mock("../components/Toast", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../components/Toast")>()),
  toast: vi.fn(),
}));
const confirmAction = vi.fn(async (_opts: { message: string }) => true);
vi.mock("../components/ConfirmDialog", () => ({
  confirmAction: (opts: { message: string }) => confirmAction(opts),
}));

beforeEach(() => {
  useStore.setState({ whoami: { authenticated: true, subject: "alice", org: "dev", roles: ["ADMIN"] } });
  // list_mine is unread unless a case puts its rows in the store.
  listMine.mockRejectedValue(new Error("unread"));
  listGrants.mockResolvedValue({
    rows: [
      grant("alice", { role: "admin" }),
      grant("bob", { status: "pending", pending_since: "2025-03-05 09:00:00" }),
      grant("carol", { status: "pending", pending_since: "2025-03-06 09:00:00" }),
    ],
  });
});
afterEach(() => {
  cleanup();
  listMine.mockReset();
  removeCodeRepo.mockReset();
  removeCodeRepoAll.mockReset();
  approveGrant.mockReset();
  confirmAction.mockClear();
  vi.mocked(toast).mockClear();
});

describe("AccessTab rows", () => {
  it("draws a request's wait and a reader's grant time with ListTime", async () => {
    render(<AccessTab id={{ org: "dev", namespace: "code-app" }} />);
    const waiting = await screen.findByRole("region", { name: "Waiting for approval" });
    const asked = waiting.querySelectorAll("time");
    expect([...asked].map((t) => t.getAttribute("dateTime"))).toEqual([
      "2025-03-05T09:00:00.000Z",
      "2025-03-06T09:00:00.000Z",
    ]);
    const readers = screen.getByRole("region", { name: "Readers" });
    const table = within(readers).getByRole("table", { name: "Readers" });
    const added = within(table).getByText(/by alice$/);
    expect(added.querySelector("time")).toHaveAttribute("dateTime", "2025-03-04T10:00:00.000Z");
  });

  // No waiting row has a primary Approve: a list of them would be a column of primaries.
  it("gives no waiting row a primary button", async () => {
    render(<AccessTab id={{ org: "dev", namespace: "code-app" }} />);
    const waiting = await screen.findByRole("region", { name: "Waiting for approval" });
    const approves = within(waiting).getAllByRole("button", { name: /^Approve as/ });
    expect(approves).toHaveLength(2);
    for (const b of approves) expect(b.className).not.toMatch(/primary/);
    expect(within(waiting).getAllByRole("button", { name: "Decline" })[0].className).toMatch(/secondary/);
  });
});

describe("AccessTab's Retire for a maintainer", () => {
  it("retires an index the deployment config lists, saying an operator should remove its entry", async () => {
    removeCodeRepo.mockResolvedValue({
      repo: "acme/app",
      branch: "main",
      purged_tables: 3,
      erasure_id: "era-12345678",
      mirror_removed: false,
    });
    const repo = { org: "dev", namespace: "code-app", repo: "acme/app", branch: "main", source: "config" } as never;
    render(<AccessTab id={{ org: "dev", namespace: "code-app" }} repo={repo} />);
    await screen.findByRole("region", { name: "Waiting for approval" });
    const section = screen.getByRole("region", { name: "Retire" });
    expect(section).toHaveTextContent("The deployment config still lists this index");
    const retire = within(section).getByRole("button", { name: "Retire…" });
    expect(retire).not.toHaveAttribute("aria-disabled", "true");
    fireEvent.click(retire);
    await vi.waitFor(() => expect(removeCodeRepo).toHaveBeenCalledWith("dev", "code-app"));
    expect(confirmAction.mock.calls[0][0].message).toContain("an operator should remove its entry there");
  });
});

describe("AccessTab's Retire where the page manages no repository", () => {
  it("is off for a configured index, and the repository's retirement is not offered", async () => {
    const row = (namespace: string, branch: string) =>
      ({ org: "dev", namespace, repo: "acme/app", branch, source: "config", my_role: "admin" }) as never;
    const repo = row("code-app", "main");
    render(
      <AccessTab
        id={{ org: "dev", namespace: "code-app" }}
        repo={repo}
        siblings={[repo, row("code-app-1-2", "1.2")]}
        selfService={false}
      />,
    );
    await screen.findByRole("region", { name: "Waiting for approval" });
    const section = screen.getByRole("region", { name: "Retire" });
    expect(section).toHaveTextContent("An operator retires it by removing its entry");
    const retire = within(section).getByRole("button", { name: "Retire…" });
    expect(retire).toBeDisabled();
    fireEvent.click(retire);
    expect(screen.queryByRole("button", { name: "Retire every branch…" })).toBeNull();
    await new Promise((r) => setTimeout(r, 20));
    expect(confirmAction).not.toHaveBeenCalled();
    expect(removeCodeRepo).not.toHaveBeenCalled();
  });
});

describe("AccessTab's Retire every branch", () => {
  it("retires the branches the caller maintains in one call, naming each in the confirmation", async () => {
    removeCodeRepoAll.mockResolvedValue({
      org: "dev",
      repo: "acme/app",
      removed: [{ namespace: "code-app-1-2" }, { namespace: "code-app" }],
      refused: [],
    });
    const onRetired = vi.fn();
    const row = (namespace: string, branch: string, my_role: string) =>
      ({ org: "dev", namespace, repo: "acme/app", branch, source: "registry", my_role }) as never;
    const repo = row("code-app", "main", "admin");
    const siblings = [repo, row("code-app-1-2", "1.2", "admin"), row("code-app-1-1", "1.1", "viewer")];
    render(
      <AccessTab id={{ org: "dev", namespace: "code-app" }} repo={repo} siblings={siblings} onRetired={onRetired} />,
    );
    await screen.findByRole("region", { name: "Waiting for approval" });
    fireEvent.click(screen.getByRole("button", { name: "Retire every branch…" }));
    await vi.waitFor(() =>
      expect(removeCodeRepoAll).toHaveBeenCalledWith("dev", "code-app", "acme/app", ["code-app", "code-app-1-2"]),
    );
    const message = confirmAction.mock.calls[0][0].message;
    expect(message).toContain("code-app (main), code-app-1-2 (1.2).");
    expect(message).not.toContain("code-app-1-1");
    await vi.waitFor(() => expect(onRetired).toHaveBeenCalled());
  });

  it("stays on a branch the server refused to retire, and re-reads its siblings", async () => {
    removeCodeRepoAll.mockResolvedValue({
      org: "dev",
      repo: "acme/app",
      removed: [{ namespace: "code-app-1-2" }],
      refused: [{ namespace: "code-app", branch: "main", code: "REPO_NAMESPACE_SHARED", message: "" }],
    });
    const onRetired = vi.fn();
    const onChanged = vi.fn();
    const row = (namespace: string, branch: string) =>
      ({ org: "dev", namespace, repo: "acme/app", branch, source: "config", my_role: "admin" }) as never;
    const repo = row("code-app", "main");
    render(
      <AccessTab
        id={{ org: "dev", namespace: "code-app" }}
        repo={repo}
        siblings={[repo, row("code-app-1-2", "1.2")]}
        onRetired={onRetired}
        onChanged={onChanged}
      />,
    );
    await screen.findByRole("region", { name: "Waiting for approval" });
    fireEvent.click(screen.getByRole("button", { name: "Retire every branch…" }));
    await vi.waitFor(() => expect(onChanged).toHaveBeenCalled());
    expect(onRetired).not.toHaveBeenCalled();
  });

  it("runs one retirement of a repository at a time, across leaving its page", async () => {
    let finish: (v: unknown) => void = () => {};
    removeCodeRepoAll.mockReturnValue(new Promise((resolve) => (finish = resolve)));
    const row = (namespace: string, branch: string) =>
      ({ org: "dev", namespace, repo: "acme/app", branch, source: "registry", my_role: "admin" }) as never;
    const repo = row("code-app", "main");
    const page = () => (
      <AccessTab id={{ org: "dev", namespace: "code-app" }} repo={repo} siblings={[repo, row("code-app-1-2", "1.2")]} />
    );
    const first = render(page());
    await screen.findByRole("region", { name: "Waiting for approval" });
    fireEvent.click(screen.getByRole("button", { name: "Retire every branch…" }));
    await vi.waitFor(() => expect(removeCodeRepoAll).toHaveBeenCalledTimes(1));
    first.unmount();
    render(page());
    await screen.findByRole("region", { name: "Waiting for approval" });
    fireEvent.click(screen.getByRole("button", { name: "Retire every branch…" }));
    await new Promise((r) => setTimeout(r, 20));
    expect(confirmAction).toHaveBeenCalledTimes(1);
    expect(removeCodeRepoAll).toHaveBeenCalledTimes(1);
    finish({ org: "dev", repo: "acme/app", removed: [], refused: [] });
  });

  it("leaves a branch retired and not erased, as one it erases", async () => {
    // The erasure did not start: the server answers every retired branch in `refused`.
    const notErased = (namespace: string, branch: string) => ({
      namespace,
      branch,
      code: "OVERLOADED",
      message: "retired, and not erased",
      retired: true,
    });
    removeCodeRepoAll.mockResolvedValue({
      org: "dev",
      repo: "acme/app",
      removed: [],
      refused: [notErased("code-app-1-2", "1.2"), notErased("code-app", "main")],
    });
    const onRetired = vi.fn();
    const row = (namespace: string, branch: string) =>
      ({ org: "dev", namespace, repo: "acme/app", branch, source: "registry", my_role: "admin" }) as never;
    const repo = row("code-app", "main");
    render(
      <AccessTab
        id={{ org: "dev", namespace: "code-app" }}
        repo={repo}
        siblings={[repo, row("code-app-1-2", "1.2")]}
        onRetired={onRetired}
      />,
    );
    await screen.findByRole("region", { name: "Waiting for approval" });
    fireEvent.click(screen.getByRole("button", { name: "Retire every branch…" }));
    await vi.waitFor(() => expect(onRetired).toHaveBeenCalled());
  });

  it("re-reads the siblings when only another branch was retired, erased or not", async () => {
    removeCodeRepoAll.mockResolvedValue({
      org: "dev",
      repo: "acme/app",
      removed: [],
      refused: [
        { namespace: "code-app-1-2", branch: "1.2", code: "INTERNAL_ERROR", message: "", retired: true },
        { namespace: "code-app", branch: "main", code: "GRANT_BUSY", message: "", retired: false },
      ],
    });
    const onRetired = vi.fn();
    const onChanged = vi.fn();
    const row = (namespace: string, branch: string) =>
      ({ org: "dev", namespace, repo: "acme/app", branch, source: "registry", my_role: "admin" }) as never;
    const repo = row("code-app", "main");
    render(
      <AccessTab
        id={{ org: "dev", namespace: "code-app" }}
        repo={repo}
        siblings={[repo, row("code-app-1-2", "1.2")]}
        onRetired={onRetired}
        onChanged={onChanged}
      />,
    );
    await screen.findByRole("region", { name: "Waiting for approval" });
    fireEvent.click(screen.getByRole("button", { name: "Retire every branch…" }));
    await vi.waitFor(() => expect(onChanged).toHaveBeenCalled());
    expect(onRetired).not.toHaveBeenCalled();
  });

  it("starts no branch's retirement while its repository's retirement runs", async () => {
    let finish: (v: unknown) => void = () => {};
    removeCodeRepoAll.mockReturnValue(new Promise((resolve) => (finish = resolve)));
    const row = (namespace: string, branch: string) =>
      ({ org: "dev", namespace, repo: "acme/app", branch, source: "registry", my_role: "admin" }) as never;
    const repo = row("code-app", "main");
    const first = render(
      <AccessTab
        id={{ org: "dev", namespace: "code-app" }}
        repo={repo}
        siblings={[repo, row("code-app-1-2", "1.2")]}
      />,
    );
    await screen.findByRole("region", { name: "Waiting for approval" });
    fireEvent.click(screen.getByRole("button", { name: "Retire every branch…" }));
    await vi.waitFor(() => expect(removeCodeRepoAll).toHaveBeenCalledTimes(1));
    first.unmount();
    const other = row("code-app-1-2", "1.2");
    render(<AccessTab id={{ org: "dev", namespace: "code-app-1-2" }} repo={other} siblings={[repo, other]} />);
    await screen.findByRole("region", { name: "Waiting for approval" });
    fireEvent.click(screen.getByRole("button", { name: "Retire…" }));
    await new Promise((r) => setTimeout(r, 20));
    expect(confirmAction).toHaveBeenCalledTimes(1);
    expect(removeCodeRepo).not.toHaveBeenCalled();
    finish({ org: "dev", repo: "acme/app", removed: [], refused: [] });
  });

  it("is not offered when the caller maintains this branch alone", async () => {
    const repo = { org: "dev", namespace: "code-app", repo: "acme/app", branch: "main", source: "registry" } as never;
    render(<AccessTab id={{ org: "dev", namespace: "code-app" }} repo={repo} siblings={[repo]} />);
    await screen.findByRole("region", { name: "Waiting for approval" });
    expect(screen.queryByRole("button", { name: "Retire every branch…" })).toBeNull();
  });
});

describe("AccessTab before whoami is read", () => {
  it("names no requirement while the caller is unknown, though the readers answered, and sends nothing", async () => {
    useStore.setState({ whoami: null });
    render(<AccessTab id={{ org: "dev", namespace: "code-app" }} />);
    const waiting = await screen.findByRole("region", { name: "Waiting for approval" });
    expect(screen.queryByText(/^Needs maintainer/)).toBeNull();
    const decline = within(waiting).getAllByRole("button", { name: "Decline" })[0];
    expect(decline).toHaveAccessibleDescription("Your role on this namespace is still loading.");
    for (const b of [
      decline,
      within(waiting).getByRole("button", { name: "Approve all" }),
      screen.getByRole("button", { name: "Remove alice" }),
    ])
      fireEvent.click(b);
    await new Promise((r) => setTimeout(r, 20));
    expect(approveGrant).not.toHaveBeenCalled();
    expect(revokeGrant).not.toHaveBeenCalled();
  });
});

describe("AccessTab for a reader who is no maintainer", () => {
  const line = "Needs maintainer on acme/app @ main. A maintainer of it can grant that.";
  const repo = { org: "dev", namespace: "code-app", repo: "acme/app", branch: "main", source: "registry" } as never;

  it("shows every maintainer control unavailable, named by the repository, and sends nothing", async () => {
    useStore.setState({ whoami: { authenticated: true, subject: "dave", org: "dev", roles: ["VIEWER"] } });
    listGrants.mockResolvedValue({
      rows: [
        grant("alice", { role: "admin" }),
        grant("dave"),
        grant("bob", { status: "pending", pending_since: "2025-03-05 09:00:00" }),
        grant("carol", { status: "pending", pending_since: "2025-03-06 09:00:00" }),
      ],
    });
    render(<AccessTab id={{ org: "dev", namespace: "code-app" }} repo={repo} />);
    const waiting = await screen.findByRole("region", { name: "Waiting for approval" });
    expect(screen.getByTestId("access-locked")).toHaveTextContent(line);
    expect(screen.getByLabelText("Join rule")).toHaveAccessibleDescription(line);
    const unavailable = (b: HTMLElement) => {
      expect(b).toHaveAttribute("aria-disabled", "true");
      expect(b).toHaveAccessibleDescription(line);
    };
    unavailable(within(waiting).getByRole("button", { name: "Approve all" }));
    for (const b of within(waiting).getAllByRole("button", { name: /^(Approve as|Decline)/ })) unavailable(b);
    unavailable(screen.getByRole("button", { name: "Remove alice" }));
    unavailable(within(screen.getByRole("form", { name: "Add a reader" })).getByRole("button", { name: "Add" }));
    unavailable(screen.getByRole("button", { name: "Description & more" }));
    unavailable(screen.getByRole("button", { name: "Retire…" }));
    expect(screen.queryByRole("button", { name: "Remove dave" })).toBeNull();
    const field = screen.getByLabelText("Login handle or email of the reader to add");
    expect(field).toBeDisabled();
    // The members dialog's help, shared.
    expect(field).toHaveAccessibleDescription(/^A login handle is the name a person signs in with/);
    for (const b of [
      screen.getByRole("button", { name: "Description & more" }),
      within(screen.getByRole("form", { name: "Add a reader" })).getByRole("button", { name: "Add" }),
      within(waiting).getByRole("button", { name: "Approve all" }),
      ...within(waiting).getAllByRole("button", { name: /^(Approve as|Decline)/ }),
      screen.getByRole("button", { name: "Remove alice" }),
      screen.getByRole("button", { name: "Retire…" }),
    ])
      fireEvent.click(b);
    await new Promise((r) => setTimeout(r, 20));
    expect(approveGrant).not.toHaveBeenCalled();
    expect(revokeGrant).not.toHaveBeenCalled();
    expect(removeCodeRepo).not.toHaveBeenCalled();
    expect(screen.queryByRole("alertdialog")).toBeNull();
    expect(screen.queryByRole("dialog")).toBeNull();
  });
});

describe("AccessTab's reasons for an unread or a scoped caller", () => {
  const repo = { org: "dev", namespace: "code-app", repo: "acme/app", branch: "main", source: "registry" } as never;

  it("says the access could not be checked when the readers cannot be read", async () => {
    useStore.setState({ whoami: { authenticated: true, subject: "dave", org: "dev", roles: ["VIEWER"] } });
    listGrants.mockRejectedValue(new Error("down"));
    render(<AccessTab id={{ org: "dev", namespace: "code-app" }} repo={repo} />);
    const line = "Couldn't check your access to acme/app @ main.";
    expect(await screen.findByTestId("access-locked")).toHaveTextContent(line);
    expect(screen.getByLabelText("Join rule")).toHaveAccessibleDescription(line);
    for (const name of ["Description & more", "Retire…"])
      expect(screen.getByRole("button", { name })).toHaveAccessibleDescription(line);
    fireEvent.click(screen.getByRole("button", { name: "Retire…" }));
    expect(removeCodeRepo).not.toHaveBeenCalled();
  });

  it("names the maintainer role when the readers read refuses the caller, who is then no reader", async () => {
    useStore.setState({ whoami: { authenticated: true, subject: "dave", org: "dev", roles: ["VIEWER"] } });
    listGrants.mockRejectedValue(new ApiError({ status: 403, code: "AUTH_INSUFFICIENT" }));
    render(<AccessTab id={{ org: "dev", namespace: "code-app" }} repo={repo} />);
    expect(await screen.findByTestId("access-locked")).toHaveTextContent(/^Needs maintainer on acme\/app @ main\./);
    fireEvent.click(screen.getByRole("button", { name: "Retire…" }));
    expect(removeCodeRepo).not.toHaveBeenCalled();
  });

  it("on a restricted repository, says a refused readers read could not check the access", async () => {
    useStore.setState({ whoami: { authenticated: true, subject: "dave", org: "dev", roles: ["VIEWER"] } });
    listGrants.mockRejectedValue(new ApiError({ status: 403, code: "AUTH_INSUFFICIENT" }));
    const restricted = { ...(repo as object), classification: "restricted" } as never;
    render(<AccessTab id={{ org: "dev", namespace: "code-app" }} repo={restricted} />);
    expect(await screen.findByTestId("access-locked")).toHaveTextContent(
      "Couldn't check your access to acme/app @ main.",
    );
  });

  it.each([
    [
      "a maintainer whose token claims below admin",
      { roles: ["VIEWER"], namespaces: ["code-app"] },
      "admin",
      "To change its access, your token must carry an admin claim.",
    ],
    [
      "an admin claim over `*` with no direct grant",
      { roles: ["ADMIN"], namespaces: ["*"], reads_org: true },
      null,
      "To change its access, your token must name code-app, and you need a direct maintainer grant on acme/app @ main.",
    ],
  ])(
    "on a restricted repository, keeps %s from every maintainer write, and sends nothing",
    async (_l, token, own, line) => {
      useStore.setState({
        whoami: { authenticated: true, subject: "dave", org: "dev", ...token },
        myNamespaces: own
          ? [
              {
                namespace: "code-app",
                role: own,
                status: "active",
                visibility: "private",
                description: "",
                joined_at: null,
                is_new: false,
              } as never,
            ]
          : [],
      });
      listGrants.mockResolvedValue({
        rows: [
          grant("dave", { role: "admin" }),
          grant("bob", { status: "pending", pending_since: "2025-03-05 09:00:00" }),
        ],
      });
      const restricted = { ...(repo as object), classification: "restricted" } as never;
      render(<AccessTab id={{ org: "dev", namespace: "code-app" }} repo={restricted} />);
      expect(await screen.findByTestId("access-locked")).toHaveTextContent(line);
      const approve = screen.getAllByRole("button", { name: /^Approve as/ })[0];
      const retire = screen.getByRole("button", { name: "Retire…" });
      for (const b of [approve, retire]) {
        expect(b).toHaveAttribute("aria-disabled", "true");
        fireEvent.click(b);
      }
      await new Promise((r) => setTimeout(r, 20));
      expect(approveGrant).not.toHaveBeenCalled();
      expect(removeCodeRepo).not.toHaveBeenCalled();
      useStore.setState({ myNamespaces: null });
    },
  );

  it("on a restricted repository, says what its gate lacks when the readers read is refused", async () => {
    useStore.setState({
      whoami: { authenticated: true, subject: "dave", org: "dev", roles: ["VIEWER"], namespaces: ["*"] },
      myNamespaces: [],
    });
    listGrants.mockRejectedValue(new ApiError({ status: 403, code: "AUTH_INSUFFICIENT" }));
    const restricted = { ...(repo as object), classification: "restricted" } as never;
    render(<AccessTab id={{ org: "dev", namespace: "code-app" }} repo={restricted} />);
    expect(await screen.findByTestId("access-locked")).toHaveTextContent(
      "To change its access, your token must name code-app and carry an admin claim, and you need a direct maintainer grant on acme/app @ main.",
    );
    useStore.setState({ myNamespaces: null });
  });

  it("tells a flat admin claim with no grant row its access could not be checked while list_mine is unread", async () => {
    // The token names the repository and its subject holds no row there: list_mine carries
    // the role the claim holds, and that read failed.
    useStore.setState({
      whoami: { authenticated: true, subject: "dana", org: "dev", roles: ["ADMIN"], namespaces: ["code-app"] },
      myNamespaces: null,
    });
    render(<AccessTab id={{ org: "dev", namespace: "code-app" }} repo={repo} />);
    expect(await screen.findByTestId("access-locked")).toHaveTextContent(
      "Couldn't check your access to acme/app @ main.",
    );
    cleanup();
    // Read as maintainer there: the controls are the maintainer's.
    useStore.setState({
      myNamespaces: [{ namespace: "code-app", role: "jwt", status: "active", token_role: "admin" }] as never,
    });
    render(<AccessTab id={{ org: "dev", namespace: "code-app" }} repo={repo} />);
    await screen.findByRole("region", { name: "Waiting for approval" });
    expect(screen.queryByTestId("access-locked")).toBeNull();
    useStore.setState({ myNamespaces: null });
  });

  it("says the server decides for a scoped token with no grant row", async () => {
    useStore.setState({
      whoami: { authenticated: true, subject: "dave", org: "dev", roles: [], namespaces: ["code-app"] },
    });
    render(<AccessTab id={{ org: "dev", namespace: "code-app" }} repo={repo} />);
    expect(await screen.findByTestId("access-locked")).toHaveTextContent(
      "The server decides this token's access to acme/app @ main; it does not show here.",
    );
  });

  it("keeps a maintainer's controls shut for a delegated token that acts as a reader there", async () => {
    // alice maintains the repository (the readers list); this token acts within a reader's grant.
    useStore.setState({
      whoami: { authenticated: true, subject: "alice", org: "dev", roles: ["ADMIN"], delegated: true },
      myNamespaces: [{ namespace: "code-app", role: "admin", status: "active", token_role: "viewer" }] as never,
    });
    render(<AccessTab id={{ org: "dev", namespace: "code-app" }} repo={repo} />);
    expect(await screen.findByTestId("access-locked")).toHaveTextContent(
      "Needs maintainer on acme/app @ main. This token acts as reader there: its own role, and any grant it acts within there, limit it.",
    );
    useStore.setState({ myNamespaces: null });
  });

  it("shows a reader Reader instead on a pending maintainer request, unavailable, and sends nothing", async () => {
    useStore.setState({ whoami: { authenticated: true, subject: "dave", org: "dev", roles: ["VIEWER"] } });
    listGrants.mockResolvedValue({
      rows: [
        grant("alice", { role: "admin" }),
        grant("dave"),
        grant("erin", { status: "pending", role: "admin", pending_since: "2025-03-05 09:00:00" }),
      ],
    });
    render(<AccessTab id={{ org: "dev", namespace: "code-app" }} repo={repo} />);
    const instead = await screen.findByRole("button", { name: "Reader instead" });
    expect(instead).toHaveAttribute("aria-disabled", "true");
    expect(instead).toHaveAccessibleDescription(
      "Needs maintainer on acme/app @ main. A maintainer of it can grant that.",
    );
    fireEvent.click(instead);
    await new Promise((r) => setTimeout(r, 20));
    expect(approveGrant).not.toHaveBeenCalled();
  });
});

describe("AccessTab for a caller with no row on the repository", () => {
  const line = "Needs maintainer on acme/app @ main. A maintainer of it can grant that.";
  const repo = { org: "dev", namespace: "code-app", repo: "acme/app", branch: "main", source: "registry" } as never;
  const unavailable = (b: HTMLElement) => {
    expect(b).toHaveAttribute("aria-disabled", "true");
    expect(b).toHaveAccessibleDescription(line);
  };
  // list_mine read the token's roles and answered no row for the repository.
  const noRow = () => Object.assign([], { token_roles_read: true });

  afterEach(() => {
    approveGrant.mockReset();
    revokeGrant.mockReset();
    resetNamespaceRoleCache();
    useStore.setState({ myNamespaces: null });
  });

  // An org admin's own reach covers no repository above viewer (`authz._reach_covers`), and
  // platform_admin gives no reach: a platform admin reads the readers and manages nothing.
  it("offers a platform admin none of a maintainer's controls, and sends nothing", async () => {
    useStore.setState({
      whoami: { authenticated: true, subject: "pat", org: "dev", roles: ["PLATFORM_ADMIN"], reads_org: true },
      myNamespaces: noRow(),
    });
    render(<AccessTab id={{ org: "dev", namespace: "code-app" }} repo={repo} />);
    const waiting = await screen.findByRole("region", { name: "Waiting for approval" });
    expect(screen.getByTestId("access-locked")).toHaveTextContent(line);
    expect(screen.getByLabelText("Join rule")).toHaveAccessibleDescription(line);
    const controls = [
      screen.getByRole("button", { name: "Description & more" }),
      within(waiting).getByRole("button", { name: "Approve all" }),
      ...within(waiting).getAllByRole("button", { name: /^(Approve as|Decline)/ }),
      screen.getByRole("button", { name: "Remove alice" }),
      within(screen.getByRole("form", { name: "Add a reader" })).getByRole("button", { name: "Add" }),
      screen.getByRole("button", { name: "Retire…" }),
    ];
    for (const b of controls) {
      unavailable(b);
      fireEvent.click(b);
    }
    expect(screen.getByLabelText("Login handle or email of the reader to add")).toBeDisabled();
    await new Promise((r) => setTimeout(r, 20));
    expect(approveGrant).not.toHaveBeenCalled();
    expect(revokeGrant).not.toHaveBeenCalled();
    expect(removeCodeRepo).not.toHaveBeenCalled();
    expect(screen.queryByRole("alertdialog")).toBeNull();
  });

  // The repository's rows decide such a caller's role, so the tab reads them where the store
  // holds none.
  it("reads list_mine for a platform admin where the store holds no rows", async () => {
    useStore.setState({
      whoami: { authenticated: true, subject: "pat", org: "dev", roles: ["PLATFORM_ADMIN"], reads_org: true },
      myNamespaces: null,
    });
    listMine.mockResolvedValue(noRow());
    render(<AccessTab id={{ org: "dev", namespace: "code-app" }} repo={repo} />);
    await screen.findByRole("region", { name: "Waiting for approval" });
    await vi.waitFor(() => expect(screen.getByTestId("access-locked")).toHaveTextContent(line));
    expect(listMine).toHaveBeenCalledWith("dev");
    unavailable(screen.getByRole("button", { name: "Retire…" }));
    unavailable(within(screen.getByRole("form", { name: "Add a reader" })).getByRole("button", { name: "Add" }));
  });

  // A `*` claim covers the namespaces of its token's own org (`can_access`): in another org
  // a platform admin opened, the reach is all the token has, and it covers no repository.
  it("offers a platform admin's `*` token none of a maintainer's controls in another org", async () => {
    useStore.setState({
      whoami: {
        authenticated: true,
        subject: "pat",
        org: "dev",
        roles: ["PLATFORM_ADMIN"],
        namespaces: ["*"],
        reads_org: true,
      },
      myNamespaces: noRow(),
    });
    const other = { ...(repo as object), org: "acme" } as never;
    render(<AccessTab id={{ org: "acme", namespace: "code-app" }} repo={other} />);
    const waiting = await screen.findByRole("region", { name: "Waiting for approval" });
    expect(screen.getByTestId("access-locked")).toBeInTheDocument();
    const controls = [
      screen.getByRole("button", { name: "Description & more" }),
      ...within(waiting).getAllByRole("button", { name: /^(Approve as|Decline)/ }),
      screen.getByRole("button", { name: "Remove alice" }),
      within(screen.getByRole("form", { name: "Add a reader" })).getByRole("button", { name: "Add" }),
      screen.getByRole("button", { name: "Retire…" }),
    ];
    for (const b of controls) {
      expect(b).toHaveAttribute("aria-disabled", "true");
      fireEvent.click(b);
    }
    await new Promise((r) => setTimeout(r, 20));
    expect(approveGrant).not.toHaveBeenCalled();
    expect(revokeGrant).not.toHaveBeenCalled();
    expect(removeCodeRepo).not.toHaveBeenCalled();
    expect(screen.queryByRole("alertdialog")).toBeNull();
  });

  // The gate admits an org admin's own token to the ops that administer access on every
  // namespace of its org, a repository included (`authz._administers_access`), and to no
  // other admin op there: the join rule, the settings and the retirement stay a maintainer's.
  it("offers an org admin's own token the readers' controls, and no other maintainer control", async () => {
    useStore.setState({
      whoami: {
        authenticated: true,
        subject: "olga",
        org: "dev",
        roles: ["ORG_ADMIN"],
        reads_org: true,
        org_reach: true,
      },
      myNamespaces: noRow(),
    });
    render(<AccessTab id={{ org: "dev", namespace: "code-app" }} repo={repo} />);
    const waiting = await screen.findByRole("region", { name: "Waiting for approval" });
    expect(screen.getByTestId("access-locked")).toHaveTextContent(line);
    expect(screen.getByLabelText("Join rule")).toHaveAccessibleDescription(line);
    for (const name of ["Description & more", "Retire…"]) {
      const b = screen.getByRole("button", { name });
      unavailable(b);
      fireEvent.click(b);
    }
    expect(removeCodeRepo).not.toHaveBeenCalled();
    expect(screen.queryByRole("alertdialog")).toBeNull();
    expect(screen.queryByRole("dialog")).toBeNull();
    // The readers' controls are the org admin's to use.
    const add = screen.getByRole("form", { name: "Add a reader" });
    expect(within(add).getByLabelText("Login handle or email of the reader to add")).not.toBeDisabled();
    expect(within(add).getByRole("button", { name: "Add" })).not.toHaveAccessibleDescription(line);
    for (const b of [
      within(waiting).getByRole("button", { name: "Approve all" }),
      ...within(waiting).getAllByRole("button", { name: /^(Approve as|Decline)/ }),
      screen.getByRole("button", { name: "Remove alice" }),
    ])
      expect(b).not.toHaveAttribute("aria-disabled", "true");
    fireEvent.click(within(waiting).getAllByRole("button", { name: "Decline" })[0]);
    await vi.waitFor(() =>
      expect(approveGrant).toHaveBeenCalledWith({ org: "dev", namespace: "code-app" }, "bob", "reject", undefined),
    );
  });

  // The gate's claim step admits a `*` admin claim on a repository its token does not name.
  // Pins the claim's side of the cases above, which hold an own reach to the repository's
  // rows.
  it("offers a `*` admin claim every maintainer control", async () => {
    useStore.setState({
      whoami: {
        authenticated: true,
        subject: "dana",
        org: "dev",
        roles: ["ADMIN"],
        namespaces: ["*"],
        reads_org: true,
      },
      myNamespaces: noRow(),
    });
    render(<AccessTab id={{ org: "dev", namespace: "code-app" }} repo={repo} />);
    const waiting = await screen.findByRole("region", { name: "Waiting for approval" });
    expect(screen.queryByTestId("access-locked")).toBeNull();
    for (const b of [
      ...within(waiting).getAllByRole("button", { name: /^(Approve as|Decline)/ }),
      screen.getByRole("button", { name: "Description & more" }),
      screen.getByRole("button", { name: "Retire…" }),
    ])
      expect(b).not.toHaveAttribute("aria-disabled", "true");
  });

  // A `*` admin claim on a token that also names the repository is capped there at the grant
  // its subject holds (`authz.claim_cap`).
  it("holds a `*` admin claim to the reader grant on a repository its token also names", async () => {
    useStore.setState({
      whoami: {
        authenticated: true,
        subject: "dave",
        org: "dev",
        roles: ["ADMIN"],
        namespaces: ["*", "code-app"],
        reads_org: true,
      },
      myNamespaces: Object.assign(
        [{ namespace: "code-app", role: "viewer", status: "active", kind: "code" }] as never[],
        { token_roles_read: true },
      ),
    });
    listGrants.mockResolvedValue({
      rows: [
        grant("alice", { role: "admin" }),
        grant("dave"),
        grant("bob", { status: "pending", pending_since: "2025-03-05 09:00:00" }),
      ],
    });
    render(<AccessTab id={{ org: "dev", namespace: "code-app" }} repo={repo} />);
    await screen.findByRole("region", { name: "Waiting for approval" });
    expect(screen.getByTestId("access-locked")).toHaveTextContent(line);
    unavailable(screen.getAllByRole("button", { name: /^Approve as/ })[0]);
    unavailable(screen.getByRole("button", { name: "Retire…" }));
  });
});

// Fails when an approval past a source's acknowledgement is not renewed in its own
// confirm, a renewed branch stops the others, or Approve all approves past a refusal.
describe("AccessTab's approvals past a source's acknowledgement", () => {
  const HASH = "b".repeat(64);
  const stale = () => new ApiError({ status: 409, code: "CONFLICT", detail: { reason: "acknowledgement_stale" } });
  /** Approves at once, except on `refusing`, which takes the renewal pair. */
  const approvals = (refusing: (namespace: string, subject: string) => boolean) =>
    approveGrant.mockImplementation(
      async (
        t: { namespace: string },
        subject: string,
        decision: string,
        _as?: string,
        opts: Record<string, unknown> = {},
      ) => {
        if (!refusing(t.namespace, subject)) return { decision, role: "viewer" };
        if (opts.dryRun)
          return {
            decision,
            role: "viewer",
            renewal: {
              renewals: [{ namespace: t.namespace, name: "handbook", reader_count: 3, reader_count_after: 4 }],
              renewals_truncated: false,
              preview_sha256: HASH,
            },
          };
        if (opts.previewSha256 === HASH) return { decision, role: "viewer" };
        throw stale();
      },
    );

  it("renews in the confirm of one approval", async () => {
    approvals(() => true);
    render(<AccessTab id={{ org: "dev", namespace: "code-app" }} />);
    const waiting = await screen.findByRole("region", { name: "Waiting for approval" });
    fireEvent.click(within(waiting).getAllByRole("button", { name: /^Approve as/ })[0]);
    await vi.waitFor(() => expect(approveGrant).toHaveBeenCalledTimes(3));
    expect(approveGrant.mock.calls.map((c) => c[4])).toEqual([{}, { dryRun: true }, { previewSha256: HASH }]);
    expect(confirmAction.mock.calls.at(-1)?.[0]).toMatchObject({ confirmLabel: "Renew and approve" });
    await vi.waitFor(() => expect(toast).toHaveBeenCalledWith("bob can now read code-app", "ok"));
  });

  it("renews the one branch that needs it and approves the others", async () => {
    approvals((namespace) => namespace === "code-app-1-2");
    const row = (namespace: string, branch: string) =>
      ({ org: "dev", namespace, repo: "acme/app", branch, source: "registry", my_role: "admin" }) as never;
    const repo = row("code-app", "main");
    render(
      <AccessTab
        id={{ org: "dev", namespace: "code-app" }}
        repo={repo}
        siblings={[repo, row("code-app-1-2", "1.2")]}
      />,
    );
    fireEvent.click((await screen.findAllByRole("button", { name: "Approve on all 2 branches" }))[0]);
    await vi.waitFor(() => expect(toast).toHaveBeenCalledWith("bob approved on 2 of 2 branches", "ok"));
    expect(approveGrant.mock.calls.map((c) => [c[0].namespace, c[4]])).toEqual([
      ["code-app", {}],
      ["code-app-1-2", {}],
      ["code-app-1-2", { dryRun: true }],
      ["code-app-1-2", { previewSha256: HASH }],
    ]);
  });

  it("stops Approve all at the person whose approval needs a renewal, and names them", async () => {
    listGrants.mockResolvedValue({
      rows: [
        grant("alice", { role: "admin" }),
        grant("bob", { status: "pending", pending_since: "2025-03-05 09:00:00" }),
        grant("carol", { status: "pending", pending_since: "2025-03-06 09:00:00" }),
        grant("dave", { status: "pending", pending_since: "2025-03-07 09:00:00" }),
      ],
    });
    approvals((_namespace, subject) => subject === "carol");
    render(<AccessTab id={{ org: "dev", namespace: "code-app" }} />);
    const waiting = await screen.findByRole("region", { name: "Waiting for approval" });
    fireEvent.click(within(waiting).getByRole("button", { name: "Approve all" }));
    await vi.waitFor(() =>
      expect(toast).toHaveBeenCalledWith(
        "Approved 1 of 3. carol's approval needs a renewed acknowledgement: approve them on their own",
        "error",
      ),
    );
    expect(approveGrant.mock.calls.map((c) => c[1])).toEqual(["bob", "carol"]);
  });
});
