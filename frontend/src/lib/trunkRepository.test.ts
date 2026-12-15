import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { MyNamespaceEntry } from "../api";
import type { CodeRepoSummary } from "../api/code";
import { cleanup, renderHook, waitFor } from "../test/rtl";
import { knownCodeRepos, sharedCodeRepos } from "./sharedReads";
import { useTrunkRepository } from "./trunkRepository";

vi.mock("./sharedReads", async (importOriginal) => ({
  ...(await importOriginal<typeof import("./sharedReads")>()),
  sharedCodeRepos: vi.fn(),
  knownCodeRepos: vi.fn(() => undefined),
}));

const entry = (namespace: string, kind: MyNamespaceEntry["kind"]) =>
  ({ namespace, role: "viewer", visibility: "private", kind }) as MyNamespaceEntry;
const MINE = [entry("code-shop", "code"), entry("code-shop-b1", "code"), entry("team", "memory")];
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

const TOOLS = {
  org: "acme",
  namespace: "code-tools",
  repo: "github.com/acme/tools",
  branch: "main",
  primary_namespace: "code-tools",
} as CodeRepoSummary;
const WITH_TOOLS = [...MINE, entry("code-tools", "code")];

describe("useTrunkRepository", () => {
  // A failed read forgets the shared answer: no case starts with one unless it says so.
  beforeEach(() => vi.mocked(knownCodeRepos).mockReturnValue(undefined));
  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
  });

  // Fails if a memory namespace, or a view that does not want it, pays for a code.repos read.
  it("reads code.repos only for a code namespace", async () => {
    vi.mocked(sharedCodeRepos).mockResolvedValue(ROWS);
    const memory = renderHook(() => useTrunkRepository("acme", "team", MINE, true));
    expect(memory.result.current).toEqual({ loading: false, repository: "" });
    const unwanted = renderHook(() => useTrunkRepository("acme", "code-shop", MINE, false));
    expect(unwanted.result.current).toEqual({ loading: false, repository: "" });
    expect(sharedCodeRepos).not.toHaveBeenCalled();

    const trunk = renderHook(() => useTrunkRepository("acme", "code-shop", MINE, true));
    await waitFor(() => expect(trunk.result.current).toEqual({ loading: false, repository: "acme/shop" }));
    const branch = renderHook(() => useTrunkRepository("acme", "code-shop-b1", MINE, true));
    await waitFor(() => expect(branch.result.current).toEqual({ loading: false, repository: "" }));
    expect(sharedCodeRepos).toHaveBeenCalledWith("acme");
  });

  // Fails if a page picks the trunk page or the empty page before code.repos answers.
  it("loading until the read answers", async () => {
    let answer: (rows: CodeRepoSummary[]) => void = () => {};
    vi.mocked(sharedCodeRepos).mockReturnValue(new Promise((resolve) => (answer = resolve)));
    const { result } = renderHook(() => useTrunkRepository("acme", "code-shop", MINE, true));
    expect(result.current).toEqual({ loading: true, repository: "" });
    answer(ROWS);
    await waitFor(() => expect(result.current).toEqual({ loading: false, repository: "acme/shop" }));
  });

  // Fails if a page mounted after App read code.repos draws a frame of the memory page on
  // a trunk while it waits for the answer the shared read already holds.
  it("answers from the first render when the shared read holds the answer", () => {
    vi.mocked(knownCodeRepos).mockReturnValue(ROWS);
    vi.mocked(sharedCodeRepos).mockReturnValue(new Promise(() => {}));
    const { result } = renderHook(() => useTrunkRepository("acme", "code-shop", MINE, true));
    expect(result.current).toEqual({ loading: false, repository: "acme/shop" });
  });

  // Fails if a failed read leaves the page loading, or names a trunk it could not confirm.
  it("a failed read is not a trunk", async () => {
    vi.mocked(sharedCodeRepos).mockRejectedValue(new Error("down"));
    const { result } = renderHook(() => useTrunkRepository("acme", "code-shop", MINE, true));
    await waitFor(() => expect(result.current).toEqual({ loading: false, repository: "" }));
  });

  // Fails if a page that stays mounted across a namespace switch keeps its first answer: a
  // trunk indexed since reads as an index until the person leaves the page.
  it("asks the shared read again at another code namespace", async () => {
    vi.mocked(sharedCodeRepos)
      .mockResolvedValueOnce(ROWS)
      .mockResolvedValueOnce([...ROWS, TOOLS]);
    const { result, rerender } = renderHook(({ ns }) => useTrunkRepository("acme", ns, WITH_TOOLS, true), {
      initialProps: { ns: "code-shop" },
    });
    await waitFor(() => expect(result.current).toEqual({ loading: false, repository: "acme/shop" }));
    rerender({ ns: "code-tools" });
    await waitFor(() => expect(result.current).toEqual({ loading: false, repository: "acme/tools" }));
    expect(sharedCodeRepos).toHaveBeenCalledTimes(2);
  });

  // Fails if the hook's own first answer outlives a newer one another reader cached.
  it("the shared read's answer comes before the hook's own", async () => {
    vi.mocked(sharedCodeRepos).mockResolvedValue(ROWS);
    const { result, rerender } = renderHook(() => useTrunkRepository("acme", "code-tools", WITH_TOOLS, true));
    await waitFor(() => expect(result.current).toEqual({ loading: false, repository: "" }));
    vi.mocked(knownCodeRepos).mockReturnValue([...ROWS, TOOLS]);
    rerender();
    expect(result.current).toEqual({ loading: false, repository: "acme/tools" });
  });
});
