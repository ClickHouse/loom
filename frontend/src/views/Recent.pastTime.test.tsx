import { cleanup, fireEvent, render, screen, waitFor } from "../test/rtl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { Coverage, MemoryListEntry, MemoryListResponse } from "../api";
import { useStore } from "../lib/state";
import { resetNamespaceRoleCache } from "../lib/namespaceRole";
import { Recent } from "./Recent";

// The Memories page with a time in the address: the read carries the time fields, pages by
// the cursor, is never refreshed, and marks each row with what happened to its key since.

vi.mock("../api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../api")>();
  return {
    ...actual,
    listMemories: vi.fn(),
    conflictKeys: vi.fn(async (): Promise<string[]> => []),
    listMine: vi.fn(async () => []),
    isAuthDisabled: () => false,
  };
});
import { listMemories } from "../api";

const COVERAGE: Coverage = {
  clock: "record",
  known_as_of: "2030-01-01T09:00:00Z",
  namespace: "team",
  complete: true,
  gaps: [],
  summary: "Record time 2030-01-01T09:00:00Z in team: complete.",
};

const entry = (key: string, more: Partial<MemoryListEntry> = {}): MemoryListEntry => ({
  memory_key: key,
  memory_type: "semantic",
  confidence: 1,
  version: 1,
  created_at: "2029-12-30T10:00:00Z",
  expires_at: null,
  pinned: false,
  tags: [],
  agent: "bot",
  user_id: "-",
  session_id: "-",
  value: `text of ${key}`,
  verdict: "value",
  recorded_at: "2029-12-30T10:00:00Z",
  since: "current",
  ...more,
});

const page = (entries: MemoryListEntry[], more: Partial<MemoryListResponse> = {}): MemoryListResponse => ({
  entries,
  truncated: false,
  total: 0,
  today: 0,
  coverage: COVERAGE,
  next_cursor: null,
  ...more,
});

function at(search: string) {
  window.history.replaceState(null, "", `/${search}`);
  useStore.setState({
    authed: true,
    whoami: { authenticated: true, subject: "w@example.com", org: "dev", roles: ["WRITER"], namespaces: ["team"] },
    myNamespaces: [],
    identity: { org: "dev", namespace: "team", agent: "loom-ui" },
    view: "memories",
  });
}

describe("Memories at another time", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    resetNamespaceRoleCache();
  });
  afterEach(() => {
    cleanup();
    vi.useRealTimers();
    window.history.replaceState(null, "", "/");
    useStore.setState({ whoami: null, myNamespaces: null, identity: null });
  });

  it("reads with the address's time fields and follows the cursor on Load more", async () => {
    vi.mocked(listMemories)
      .mockResolvedValueOnce(page([entry("a/one")], { truncated: true, next_cursor: "c-2" }))
      .mockResolvedValueOnce(page([entry("b/two")]));
    at("?known_as_of=2030-01-01T09:00:00Z&as_of=2029-06-01");
    render(<Recent />);
    await screen.findByText("a/one");
    const [identity, limit, opts] = vi.mocked(listMemories).mock.calls[0] ?? [];
    expect(identity).toMatchObject({ org: "dev", namespace: "team", user_id: "*", session_id: "*" });
    expect(limit).toBe(100);
    expect(opts).toMatchObject({ knownAsOf: "2030-01-01T09:00:00Z", asOf: "2029-06-01" });
    expect(opts?.cursor).toBeUndefined();
    expect(opts?.offset).toBeUndefined();
    expect(screen.getByText(COVERAGE.summary)).toBeInTheDocument();
    expect(screen.getByText(/Ordered by key/)).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Load more" }));
    await screen.findByText("b/two");
    const [, , next] = vi.mocked(listMemories).mock.calls[1] ?? [];
    expect(next).toMatchObject({ knownAsOf: "2030-01-01T09:00:00Z", asOf: "2029-06-01", cursor: "c-2" });
    expect(screen.getByText("a/one")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Load more" })).not.toBeInTheDocument();
  });

  it("is read once: the 8-second refresh of the live list does not run", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    vi.mocked(listMemories).mockResolvedValue(page([entry("a/one")]));
    at("?known_as_of=2030-01-01T09:00:00Z");
    render(<Recent />);
    await screen.findByText("a/one");
    await vi.advanceTimersByTimeAsync(30_000);
    expect(listMemories).toHaveBeenCalledTimes(1);
  });

  it("marks what happened since and shows no text for a redacted or withheld row", async () => {
    vi.mocked(listMemories).mockResolvedValue(
      page([
        entry("kept"),
        entry("edited", { since: "changed" }),
        entry("gone", { since: "deleted" }),
        entry("scrubbed", { verdict: "redacted", value: null }),
        entry("refused", { withheld: "refused", value: null }),
      ]),
    );
    at("?as_of=2029-06-01");
    render(<Recent />);
    await screen.findByText("kept");
    expect(screen.getByText("text of kept")).toBeInTheDocument();
    expect(screen.getAllByText("recorded 2029-12-30T10:00:00Z · bot")).toHaveLength(5);
    expect(screen.getByText("changed since")).toBeInTheDocument();
    expect(screen.getByText("deleted since")).toBeInTheDocument();
    expect(screen.getByText(/^Redacted:/)).toBeInTheDocument();
    expect(screen.getByText(/^Withheld:/)).toBeInTheDocument();
    expect(screen.queryByText("text of scrubbed")).not.toBeInTheDocument();
    expect(screen.queryByText("text of refused")).not.toBeInTheDocument();
  });

  it("turns off the controls that read today's memories, and says why", async () => {
    vi.mocked(listMemories).mockResolvedValue(page([entry("a/one")]));
    at("?known_as_of=2030-01-01T09:00:00Z");
    render(<Recent />);
    await screen.findByText("a/one");
    expect(screen.getByLabelText("Search memories")).toBeDisabled();
    expect(screen.getByRole("button", { name: "Status" })).toBeDisabled();
    expect(screen.getByText(/read today's memories/)).toBeInTheDocument();
  });

  it("shows an error, never today's rows, for an answer without coverage", async () => {
    vi.mocked(listMemories).mockResolvedValue(page([entry("todays-row")], { coverage: null }));
    at("?known_as_of=2030-01-01T09:00:00Z");
    render(<Recent />);
    expect(await screen.findByRole("alert")).toHaveTextContent(/carries no coverage/);
    expect(screen.queryByText("todays-row")).not.toBeInTheDocument();
  });

  it("Today goes back to the live list, and the live list offers another time", async () => {
    vi.mocked(listMemories).mockResolvedValue(page([entry("a/one")]));
    at("?known_as_of=2030-01-01T09:00:00Z");
    render(<Recent />);
    await screen.findByText("a/one");
    vi.mocked(listMemories).mockResolvedValue({ entries: [], truncated: false, total: 0, today: 0 });
    fireEvent.click(screen.getByRole("button", { name: "Today" }));
    await waitFor(() => expect(window.location.search).toBe(""));
    const live = await screen.findByRole("button", { name: "Another time" });
    await waitFor(() => {
      const last = vi.mocked(listMemories).mock.calls.at(-1);
      expect(last?.[2]?.knownAsOf).toBeUndefined();
    });
    fireEvent.click(live);
    expect(screen.getByLabelText("As recorded at")).toBeInTheDocument();
  });
});
