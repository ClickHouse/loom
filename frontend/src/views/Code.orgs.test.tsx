/**
 * Two organizations' repositories of one name get a card each, which says its organization
 * and acts on its own indexes alone. A fork under its original's name is one of its branches.
 */
import { act, cleanup, render, screen, within } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { removeCodeRepoAll, type CodeRepoSummary } from "../api";
import { toast } from "../components/Toast";
import { invalidateShared } from "../lib/sharedReads";
import { useStore } from "../lib/state";
import { codeRepoFixture, stubCodeFetch } from "../test/codeRepos";
import { must } from "../test/must";
import { CodeView } from "./Code";

vi.mock("../api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../api")>();
  return { ...actual, removeCodeRepoAll: vi.fn(), isAuthDisabled: () => false };
});
vi.mock("../api/livingDocs", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api/livingDocs")>()),
  repositoryChecks: vi.fn(async () => []),
}));
vi.mock("../components/ConfirmDialog", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../components/ConfirmDialog")>()),
  confirmAction: vi.fn(async () => true),
}));
vi.mock("../components/Toast", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../components/Toast")>()),
  toast: vi.fn(),
}));

const row = (org: string): CodeRepoSummary => ({
  ...codeRepoFixture,
  org,
  namespace: `code-${org}`,
  my_role: "admin",
  source: "registry",
  docs_namespace: `code-${org}`,
  documents: {
    enabled: true,
    paths: ["docs/**/*.md"],
    link_template: "",
    namespace: "handbook",
    count: 1,
    head: "0123456789abcdef",
    left_out: 0,
    collection: "handbook",
    repo_id: "r-1",
    can_enable: true,
  },
});
const both = [row("org-a"), row("org-b")];
const card = (org: string) => screen.findByRole("region", { name: `acme/app, organization ${org}` });

function show(rows: CodeRepoSummary[]) {
  stubCodeFetch(() => rows, {
    "/v1/tracker.source.list": { sources: [], self_service: true },
    "/v1/code.index_status": null,
  });
  render(<CodeView />);
}

async function removeRepository(name: string) {
  const user = userEvent.setup();
  await user.click(await screen.findByRole("button", { name: `More actions for ${name}` }));
  const menu = await screen.findByRole("menu");
  await user.click(await within(menu).findByRole("menuitem", { name: "Remove repository…" }));
}

const forked = [
  { ...row("org-a"), repo_key: "github.com/acme/app" },
  { ...row("org-a"), namespace: "code-fork", branch: "fix", repo_key: "github.com/other/app" },
];

describe("Repositories, one name in two organizations", () => {
  beforeEach(() => {
    invalidateShared();
    useStore.setState({
      authed: true,
      identity: { org: "org-a", namespace: "default", agent: "loom-ui" },
      view: "code",
    });
    vi.mocked(removeCodeRepoAll).mockResolvedValue({ org: "org-b", repo: "acme/app", removed: [], refused: [] });
  });
  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
    vi.mocked(toast).mockClear();
    vi.mocked(removeCodeRepoAll).mockReset();
    window.history.replaceState(null, "", "/");
  });

  it("draws a card for each, saying its organization, and the filter finds one by it", async () => {
    show(both.map((b) => ({ ...b, namespace: "code-app", docs_namespace: "code-app" })));
    for (const org of ["org-a", "org-b"]) {
      expect(within(await card(org)).getByText(org)).toBeInTheDocument();
    }
    await userEvent.type(screen.getByLabelText("Filter repositories"), "org-b");
    await vi.waitFor(() => expect(screen.queryByRole("region", { name: "acme/app, organization org-a" })).toBeNull());
    expect(await card("org-b")).toBeInTheDocument();
  });

  it("offers tracker actions only in the organization whose trackers were loaded", async () => {
    show(both);
    const user = userEvent.setup();
    for (const org of ["org-a", "org-b"]) {
      const region = within(await card(org));
      await user.click(region.getByRole("button", { name: `acme/app, organization ${org}` }));
      expect(!!region.queryByRole("group", { name: "Tracker link" })).toBe(org === "org-a");
    }
  });

  it.each(["org-a", "org-b"])("removes %s's indexes alone", async (org) => {
    show(both);
    await removeRepository(`acme/app, organization ${org}`);
    await vi.waitFor(() =>
      expect(removeCodeRepoAll).toHaveBeenCalledExactlyOnceWith(org, `code-${org}`, "acme/app", [`code-${org}`]),
    );
  });

  it("removes a fork's branch with its original's, from their one card", async () => {
    show(forked);
    await removeRepository("acme/app");
    await vi.waitFor(() =>
      expect(removeCodeRepoAll).toHaveBeenCalledExactlyOnceWith("org-a", "code-org-a", "acme/app", [
        "code-org-a",
        "code-fork",
      ]),
    );
  });

  it("offers a fork's branch on the original's own page", async () => {
    window.history.replaceState(null, "", "/repositories?repo=code-org-a");
    show(forked);
    const switcher = must((await screen.findByText("Branches")).parentElement, "the branch switcher");
    expect(within(switcher).getByRole("button", { name: /fix/ })).toBeInTheDocument();
  });

  it("opens the Documents panel on the refusing organization's card alone", async () => {
    vi.mocked(removeCodeRepoAll).mockResolvedValue({
      org: "org-b",
      repo: "acme/app",
      removed: [],
      refused: [{ namespace: "code-org-b", branch: "main", code: "DOCUMENTS_PLACED", message: "", retired: false }],
    });
    show(both);
    await removeRepository("acme/app, organization org-b");
    const action = await vi.waitFor(() =>
      must(vi.mocked(toast).mock.calls.find((c) => c[2]?.action)?.[2]?.action, "the toast's action"),
    );
    act(() => action.run());
    const panel = await screen.findByRole("region", { name: "Markdown files as documents" });
    expect(await card("org-b")).toContainElement(panel);
  });

  it("names no organization on the one organization's card", async () => {
    show([row("org-a")]);
    const only = await screen.findByRole("region", { name: "acme/app" });
    expect(within(only).queryByText("organization")).toBeNull();
    expect(within(only).queryByText("org-a")).toBeNull();
  });
});
