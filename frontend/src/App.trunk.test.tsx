/** Memories on a repository's trunk code namespace: the view mounts there for its review once
 *  `code.repos` names the namespace a trunk, says it is loading until then, and keeps the
 *  repository-index page on a branch namespace and for every other memory view. */
import { Suspense } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { MyNamespaceEntry } from "./api";
import type { CodeRepoSummary } from "./api/code";
import { sharedCodeRepos } from "./lib/sharedReads";
import { type View, useStore } from "./lib/state";
import { act, cleanup, render, screen } from "./test/rtl";

vi.mock("./lib/sharedReads", async (importOriginal) => ({
  ...(await importOriginal<typeof import("./lib/sharedReads")>()),
  sharedCodeRepos: vi.fn(),
}));
// The page itself has its own tests: here only which page mounts.
vi.mock("./views/Recent", () => ({ Recent: () => <h1>Recent memories</h1> }));

import { ViewSwitch } from "./App";

const code = (namespace: string) =>
  ({ namespace, role: "viewer", visibility: "private", kind: "code" }) as MyNamespaceEntry;
const ROWS = [
  { org: "acme", namespace: "code-shop", repo: "github.com/acme/shop", branch: "main", primary_namespace: "code-shop" },
  {
    org: "acme",
    namespace: "code-shop-b1",
    repo: "github.com/acme/shop",
    branch: "b1",
    primary_namespace: "code-shop",
  },
] as CodeRepoSummary[];

function on(namespace: string, view: View) {
  useStore.setState({
    view,
    identity: { org: "acme", namespace, agent: "loom-ui" },
    myNamespaces: [code("code-shop"), code("code-shop-b1")],
  });
  return render(
    <Suspense fallback={null}>
      <ViewSwitch view={view} />
    </Suspense>,
  );
}

describe("Memories on a trunk", () => {
  beforeEach(() => {
    vi.mocked(sharedCodeRepos).mockResolvedValue(ROWS);
  });
  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
  });

  it("memories on a trunk mounts Recent; on a branch shows MemoryScopeMissing", async () => {
    on("code-shop", "memories");
    expect(await screen.findByRole("heading", { name: "Recent memories" })).toBeInTheDocument();
    cleanup();
    on("code-shop-b1", "memories");
    expect(await screen.findByText("code-shop-b1 is a repository index")).toBeInTheDocument();
    expect(screen.queryByRole("heading", { name: "Recent memories" })).toBeNull();
  });

  // Fails if a trunk flashes "is a repository index" before code.repos says it is one.
  it("while code.repos loads, the memories view shows Loading memories, never MemoryScopeMissing", async () => {
    let answer: (rows: CodeRepoSummary[]) => void = () => {};
    vi.mocked(sharedCodeRepos).mockReturnValue(new Promise((resolve) => (answer = resolve)));
    on("code-shop", "memories");
    expect(await screen.findByText("Loading memories")).toBeInTheDocument();
    expect(screen.queryByText(/is a repository index/)).toBeNull();
    await act(async () => answer(ROWS));
    expect(await screen.findByRole("heading", { name: "Recent memories" })).toBeInTheDocument();
    expect(screen.queryByText(/is a repository index/)).toBeNull();
  });

  it("other views make no code.repos read", async () => {
    on("code-shop", "recall");
    expect(await screen.findByText("code-shop is a repository index")).toBeInTheDocument();
    expect(sharedCodeRepos).not.toHaveBeenCalled();
  });
});
