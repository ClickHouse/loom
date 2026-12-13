import { cleanup, render, screen, waitFor, within } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { Coverage, Identity, MemoryDetail, MemoryHistoryEntry, MyNamespaceEntry, WhoAmI } from "../api";
import { resetNamespaceRoleCache } from "../lib/namespaceRole";
import { useStore } from "../lib/state";
import { axeViolations } from "../test/axe";
import { MemoryInspector } from "./MemoryInspector";

// Each history version is labelled against the previous version of the same memory:
// a namespace-wide read interleaves another writer's rows of the key.

const LIVE: MemoryDetail = {
  found: true,
  value: "shared text",
  memory_type: "semantic",
  confidence: 1,
  version: 3,
  pinned: false,
  created_at: "2026-09-18T09:00:00Z",
  updated_at: "2026-09-18T09:00:00Z",
  tags: ["owner:new"],
  status: "active",
  agent: "a",
};

const row = (patch: Partial<MemoryHistoryEntry>): MemoryHistoryEntry => ({
  memory_id: "m-a",
  version: 1,
  value: "shared text",
  content_sha256: "s1",
  created_at: "2026-09-18T09:00:00Z",
  tombstoned_at: null,
  redacted_at: null,
  source_trace: "",
  confidence: 1,
  tags: [],
  ...patch,
});

const HISTORY = [
  row({ version: 3, tags: ["owner:new"] }),
  row({ memory_id: "m-b", version: 2, verified_at: "2026-09-18T09:00:00Z", verified_by: "b", lock_mode: "frozen" }),
  row({ version: 1, tags: ["owner:old"] }),
];

vi.mock("./Toast", () => ({
  toast: vi.fn(),
  toastError: vi.fn(),
  toastWithId: vi.fn(),
  ToastViewport: () => null,
}));

vi.mock("../api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../api")>();
  return {
    ...actual,
    getMemory: vi.fn(async () => LIVE),
    setMemory: vi.fn(),
    pinMemory: vi.fn(),
    memoryHistory: vi.fn(async () => ({ rows: HISTORY })),
    memoryRelated: vi.fn(async () => ({ results: [] })),
    memoryLineage: vi.fn(async () => ({ steps: [] })),
    getProvenance: vi.fn(async () => ({ found: false })),
    listMemories: vi.fn(async () => ({ entries: [], total: 0 })),
    conflictKeys: vi.fn(async (): Promise<string[]> => []),
    listMine: vi.fn(async () => []),
  };
});
import { getMemory, memoryHistory, pinMemory, setMemory } from "../api";
import { toast, toastWithId } from "./Toast";

const identity = { org: "dev", namespace: "team", agent: "*" };

beforeEach(() => {
  vi.clearAllMocks();
  sessionStorage.clear();
  vi.mocked(getMemory).mockImplementation(async () => LIVE);
  vi.mocked(memoryHistory).mockImplementation(async () => ({ rows: HISTORY }));
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  useStore.setState({ whoami: null, myNamespaces: null, identity: null, inspectedMemoryKey: null });
});

describe("MemoryInspector history labels", () => {
  it("compares a version with its own memory's previous version, not the adjacent row", async () => {
    useStore.setState({ identity, inspectedMemoryKey: "k" });
    render(<MemoryInspector identity={identity} memoryKey="k" onClose={() => {}} onChanged={() => {}} />);
    await screen.findAllByText("shared text");
    await userEvent.click(screen.getByRole("button", { name: /History/ }));
    await waitFor(() => expect(memoryHistory).toHaveBeenCalled());
    expect(await screen.findByText("tags +owner:new −owner:old")).toBeInTheDocument();
    expect(screen.queryByText(/verification revoked|unlocked/)).toBeNull();
  });

  // Fails when the reason is not drawn, is drawn under another version, loses its line
  // break, or its markup becomes elements.
  it("shows why a version was rejected under that version, as text", async () => {
    const reason = "The board withdrew it.\n<b>See the minutes</b>";
    vi.mocked(memoryHistory).mockImplementation(async () => ({
      rows: [row({ version: 2, status: "rejected", rejection_reason: reason }), row({ version: 1 })],
    }));
    useStore.setState({ identity, inspectedMemoryKey: "k" });
    render(<MemoryInspector identity={identity} memoryKey="k" onClose={() => {}} onChanged={() => {}} />);
    await screen.findAllByText("shared text");
    await userEvent.click(screen.getByRole("button", { name: /History/ }));
    const shown = await screen.findAllByTestId("history-rejection-reason");
    expect(shown).toHaveLength(1);
    expect(shown[0].textContent).toBe(`Rejected: ${reason}`);
    expect(shown[0].children).toHaveLength(0);
    expect(shown[0].className).toContain("whitespace-pre-wrap");
    expect(within(shown[0].parentElement as HTMLElement).getByText("v2")).toBeInTheDocument();
  });
});

// An earlier version comes back as a new version over the head the drawer shows: one
// memory.update_by_id that names the head's hash and changes nothing but the value.

/** The server's hash of a value, as memory.get, memory.history and a write answer it. */
const sha = (value: unknown) => `sha:${JSON.stringify(value)}`;

const TEAM = { plan: "team", seats: 5 };
const HEAD: MemoryDetail = {
  ...LIVE,
  memory_id: "m-plan",
  value: { plan: "pro", seats: 9 },
  content_sha256: sha({ plan: "pro", seats: 9 }),
  tags: ["billing"],
  pinned: true,
  expires_at: "2027-01-01T00:00:00Z",
  char_limit: 2000,
};
const version = (n: number, value: unknown, patch: Partial<MemoryHistoryEntry> = {}) =>
  row({ memory_id: "m-plan", version: n, version_text: String(n), value, content_sha256: sha(value), ...patch });
const VERSIONS = [version(3, HEAD.value), version(2, TEAM), version(1, "free plan")];

const person: WhoAmI = {
  authenticated: true,
  subject: "o@example.com",
  org: "dev",
  roles: ["USER"],
  namespaces: ["team"],
};
const grant = (role: MyNamespaceEntry["role"]): MyNamespaceEntry => ({
  namespace: "team",
  role,
  status: "active",
  visibility: "private",
  description: "",
  joined_at: null,
  is_new: false,
});

/** memory.update_by_id as the server answers it for the row whose live hash is `head`: a
 *  write naming another hash is refused and one naming none is taken, as on the server.
 *  `unwritten`: the id reaches no one live row the caller can write, so nothing is written. */
function serve(head: string, state: { refusal?: [number, string]; unwritten?: boolean } = {}) {
  const writes: Record<string, unknown>[] = [];
  const written: { content_sha256: string }[] = [];
  const refuse = (status: number, code: string) =>
    Response.json({ detail: { code, message: `memory.update_by_id refused (${code})` } }, { status });
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string, init?: RequestInit) => {
      if (!String(url).endsWith("/v1/memory.update_by_id")) return Response.json({});
      const body = JSON.parse(String(init?.body));
      writes.push(body);
      if (state.unwritten) return Response.json({ updated: false });
      if (state.refusal) return refuse(...state.refusal);
      if (body.if_match_sha256 && body.if_match_sha256 !== head) return refuse(409, "PRECONDITION_FAILED");
      const answer = { updated: true, new_version: 4, content_sha256: sha(body.value) };
      written.push(answer);
      return Response.json(answer);
    }),
  );
  return { writes, written };
}

async function openVersion(
  text: RegExp,
  opts: { role?: MyNamespaceEntry["role"]; head?: MemoryDetail; rows?: MemoryHistoryEntry[] } = {},
) {
  // Each drawer counts its own reads and opens with History closed: a test may open more
  // than one, and the drawer remembers its open sections for the session.
  sessionStorage.clear();
  vi.mocked(getMemory).mockClear();
  vi.mocked(memoryHistory).mockClear();
  vi.mocked(getMemory).mockImplementation(async () => opts.head ?? HEAD);
  vi.mocked(memoryHistory).mockImplementation(async () => ({ rows: opts.rows ?? VERSIONS }));
  resetNamespaceRoleCache();
  useStore.setState({
    authed: true,
    whoami: person,
    myNamespaces: [grant(opts.role ?? "writer")],
    identity,
    inspectedMemoryKey: "k",
  });
  render(<MemoryInspector identity={identity} memoryKey="k" onClose={() => {}} onChanged={() => {}} />);
  await userEvent.click(await screen.findByRole("button", { name: /History/ }));
  await userEvent.click(await screen.findByText(text));
}

const restoreButton = () => screen.findByRole("button", { name: "Restore this version" });

async function confirmRestore() {
  await userEvent.click(await restoreButton());
  const dialog = await screen.findByRole("dialog", { name: "Restore v2" });
  await userEvent.click(within(dialog).getByRole("button", { name: "Restore" }));
}

describe("MemoryInspector history restore", () => {
  it("a restore writes the chosen version's value", async () => {
    const server = serve(HEAD.content_sha256 ?? "");
    await openVersion(/"team"/);
    await userEvent.click(await restoreButton());
    // The confirmation shows the text that becomes current and what the write does.
    const dialog = await screen.findByRole("dialog", { name: "Restore v2" });
    expect(dialog).toHaveTextContent('"plan": "team"');
    expect(dialog).toHaveTextContent("A new version is written with it; nothing is deleted.");
    expect(await axeViolations(dialog)).toEqual([]);
    expect(server.writes).toHaveLength(0);
    await userEvent.click(within(dialog).getByRole("button", { name: "Restore" }));
    await waitFor(() => expect(toast).toHaveBeenCalledWith("Restored v2 as a new version", "ok"));
    // The value as the version holds it, an object here: its text form would hash apart.
    expect(server.writes[0]?.value).toEqual(TEAM);
    expect(server.written[0]?.content_sha256).toBe(VERSIONS[1]?.content_sha256);
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "Restore v2" })).toBeNull());
    // The drawer shows what the write left: the row and its history are read again.
    await waitFor(() => expect(getMemory).toHaveBeenCalledTimes(2));
    await waitFor(() => expect(memoryHistory).toHaveBeenCalledTimes(2));
  });

  it("a restore keeps the head's tags, pin and expiry", async () => {
    const server = serve(HEAD.content_sha256 ?? "");
    await openVersion(/"team"/);
    await confirmRestore();
    await waitFor(() => expect(server.writes).toHaveLength(1));
    // The revision names the row, the value, the head's hash and the row's cap, and nothing
    // else: the tags, the pin, the files and the expiry stay the head's. A memory.set is
    // refused over a pinned head and reads the files again from the restored text.
    expect(server.writes[0]).toEqual({
      consumer: "loom-ui",
      org: "dev",
      memory_id: "m-plan",
      value: TEAM,
      if_match_sha256: HEAD.content_sha256,
      char_limit: 2000,
    });
    expect(setMemory).not.toHaveBeenCalled();
    expect(pinMemory).not.toHaveBeenCalled();
  });

  it("a redacted version offers no restore", async () => {
    const rows = [VERSIONS[0], version(2, "[REDACTED]", { redacted_at: "2026-09-19T09:00:00Z" }), VERSIONS[2]];
    await openVersion(/\[REDACTED\]/, { rows: rows as MemoryHistoryEntry[] });
    // Its diff is open, so its actions are drawn: none restores a scrubbed value.
    expect(await screen.findByRole("button", { name: /^v2/, expanded: true })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Restore this version" })).toBeNull();
    await userEvent.click(screen.getByText("free plan"));
    expect(await restoreButton()).toBeInTheDocument();
  });

  it("a restore is refused where an edit is", async () => {
    // A read_only lock in force: the button is there, unavailable, and opens nothing.
    await openVersion(/"team"/, { head: { ...HEAD, lock_mode: "read_only", lock_reason: "audited" } });
    expect(await restoreButton()).toHaveAccessibleDescription("Locked read only: unlock it to restore a version.");
    await userEvent.click(await restoreButton());
    expect(screen.queryByRole("dialog", { name: "Restore v2" })).toBeNull();
    cleanup();

    // A role below writer: the reason an edit gives.
    await openVersion(/"team"/, { role: "viewer" });
    expect(await restoreButton()).toHaveAccessibleDescription("Needs writer on team. An admin of it can grant that.");
    cleanup();

    // A lock set after the drawer read the row: the server refuses, and the row is read again.
    const locked = serve(HEAD.content_sha256 ?? "", { refusal: [423, "LOCKED"] });
    await openVersion(/"team"/);
    await confirmRestore();
    await waitFor(() =>
      expect(toastWithId).toHaveBeenCalledWith("Locked read only: nothing was restored.", "info", expect.anything()),
    );
    await waitFor(() => expect(getMemory).toHaveBeenCalledTimes(2));
    expect(locked.writes).toHaveLength(1);
    cleanup();

    // A value deleted since: no live row takes the write, and the re-read finds none.
    const gone = serve(HEAD.content_sha256 ?? "", { unwritten: true });
    await openVersion(/"team"/);
    vi.mocked(getMemory).mockImplementation(async () => ({ ...HEAD, found: false }));
    await confirmRestore();
    await waitFor(() => expect(toast).toHaveBeenCalledWith("This memory is no longer live", "info"));
    expect(gone.writes).toHaveLength(1);
    expect(toast).not.toHaveBeenCalledWith("Restored v2 as a new version", "ok");
  });

  it("a restore that wrote nothing over a live row says how an edit saves the text", async () => {
    // A live row whose id a second namespace the caller writes also holds (a restored copy
    // keeps the ids): the write by id is taken by neither. An edit writes by the key, and
    // memory.set refuses a changed value over a pinned row, so the pin comes off first.
    const held = serve(HEAD.content_sha256 ?? "", { unwritten: true });
    await openVersion(/"team"/);
    await confirmRestore();
    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith(
        "Nothing was restored. Unpin this memory, then use Edit to save the text of v2.",
        "info",
      ),
    );
    expect(held.writes).toHaveLength(1);
    await waitFor(() => expect(getMemory).toHaveBeenCalledTimes(2));
    expect(toast).not.toHaveBeenCalledWith("This memory is no longer live", "info");
    expect(toast).not.toHaveBeenCalledWith("Restored v2 as a new version", "ok");
    cleanup();

    // The same row without a pin: an edit takes the text as it is.
    vi.mocked(toast).mockClear();
    const unpinned = { ...HEAD, pinned: false };
    serve(unpinned.content_sha256 ?? "", { unwritten: true });
    await openVersion(/"team"/, { head: unpinned });
    await confirmRestore();
    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith("Nothing was restored. Use Edit to save the text of v2 instead.", "info"),
    );
    expect(toast).not.toHaveBeenCalledWith(expect.stringContaining("Unpin"), "info");
  });

  it("a restore that wrote nothing claims no more when the row cannot be read again", async () => {
    const server = serve(HEAD.content_sha256 ?? "", { unwritten: true });
    await openVersion(/"team"/);
    vi.mocked(getMemory).mockImplementation(async () => {
      throw new Error("the server did not answer");
    });
    await confirmRestore();
    await waitFor(() => expect(toast).toHaveBeenCalledWith("Nothing was restored", "info"));
    expect(server.writes).toHaveLength(1);
    // Whether the row is live is not known: the line says neither that it went nor how to
    // save the text.
    expect(toast).not.toHaveBeenCalledWith("This memory is no longer live", "info");
    expect(toast).not.toHaveBeenCalledWith(expect.stringContaining("Edit"), "info");
    expect(toast).not.toHaveBeenCalledWith("Restored v2 as a new version", "ok");
  });

  it("a head that moved since it was shown refuses the restore", async () => {
    // Another write landed after the drawer read the row: the live hash is no longer its.
    const server = serve(sha("someone else's text"));
    await openVersion(/"team"/);
    await confirmRestore();
    await waitFor(() =>
      expect(toastWithId).toHaveBeenCalledWith(
        "This memory changed since it was opened. Check the current content, then try again.",
        "info",
        expect.anything(),
      ),
    );
    // Sent with the hash the drawer showed; without one the server would have taken it.
    expect(server.writes[0]?.if_match_sha256).toBe(HEAD.content_sha256);
    expect(server.written).toHaveLength(0);
    expect(toast).not.toHaveBeenCalledWith("Restored v2 as a new version", "ok");
    await waitFor(() => expect(getMemory).toHaveBeenCalledTimes(2));
  });

  it("a refusal that leaves the row as shown keeps the confirmation open and says why", async () => {
    serve(HEAD.content_sha256 ?? "", { refusal: [409, "PINNED_CONFLICT"] });
    await openVersion(/"team"/);
    await confirmRestore();
    const dialog = await screen.findByRole("dialog", { name: "Restore v2" });
    expect(await within(dialog).findByRole("alert")).toHaveTextContent(
      "This text contradicts a pinned memory, so nothing was restored. Unpin that memory or correct it first.",
    );
    expect(toast).not.toHaveBeenCalledWith("Restored v2 as a new version", "ok");
  });
});

// With a time chosen in the address, the History section shows what the key held then,
// read with the time fields. An answer without `coverage` is today's row from a server
// that did not read them: the section shows an error, never that row's value.

const COVERAGE: Coverage = {
  clock: "record",
  known_as_of: "2026-09-01T00:00:00Z",
  as_of: null,
  namespace: "team",
  complete: true,
  gaps: [],
  summary: "Memory as recorded at 2026-09-01 00:00:00 UTC in team. Complete.",
};
const THEN: MemoryDetail = {
  ...LIVE,
  value: "text of then",
  version: 1,
  verdict: "value",
  since: "changed",
  recorded_at: "2026-08-30T10:00:00Z",
  coverage: COVERAGE,
};

describe("MemoryInspector history at another time", () => {
  /** The drawer on key `k` with the History section open, at the address `search`. */
  const openHistory = async (search: string, then: MemoryDetail, filedUnder: Identity = identity) => {
    window.history.replaceState({}, "", `/memories?${search}`);
    vi.mocked(getMemory).mockImplementation(async (_id, _key, opts) =>
      opts?.known_as_of || opts?.as_of ? then : LIVE,
    );
    useStore.setState({ identity: filedUnder, inspectedMemoryKey: "k" });
    render(<MemoryInspector identity={filedUnder} memoryKey="k" onClose={() => {}} onChanged={() => {}} />);
    await screen.findAllByText("shared text");
    await userEvent.click(screen.getByRole("button", { name: /History/ }));
  };

  afterEach(() => window.history.replaceState({}, "", "/"));

  it("shows the value as recorded then, its since badge and what the answer covers", async () => {
    await openHistory("known_as_of=2026-09-01T00%3A00%3A00Z", THEN);
    expect(await screen.findByText("text of then")).toBeInTheDocument();
    expect(screen.getByText("changed since")).toBeInTheDocument();
    expect(screen.getByText(COVERAGE.summary)).toBeInTheDocument();
    expect(screen.getByText("complete")).toBeInTheDocument();
    expect(getMemory).toHaveBeenCalledWith(
      expect.objectContaining({ namespace: "team" }),
      "k",
      expect.objectContaining({ known_as_of: "2026-09-01T00:00:00Z" }),
    );
    // Today's version list is not drawn under a chosen time.
    expect(screen.queryByText("tags +owner:new −owner:old")).toBeNull();
  });

  it("reads then under the user and session the row is filed under", async () => {
    const filedUnder: Identity = { ...identity, agent: "a", user_id: "u-7", session_id: "s-3" };
    await openHistory("known_as_of=2026-09-01T00%3A00%3A00Z", THEN, filedUnder);
    expect(await screen.findByText("text of then")).toBeInTheDocument();
    // The server reads under (agent, user_id, session_id): a read that left the last two
    // out would ask for the caller's own `-` row and find nothing.
    expect(getMemory).toHaveBeenCalledWith(
      filedUnder,
      "k",
      expect.objectContaining({ known_as_of: "2026-09-01T00:00:00Z" }),
    );
  });

  it("shows an error, never today's value, when the answer carries no coverage", async () => {
    const today: MemoryDetail = { ...LIVE, value: "today's text read as then" };
    await openHistory("known_as_of=2026-09-01T00%3A00%3A00Z", today);
    expect(await screen.findByRole("alert")).toHaveTextContent("its answer carries no coverage");
    expect(screen.queryByText("today's text read as then")).toBeNull();
    expect(screen.queryByTestId("past-time-coverage")).toBeNull();
  });

  it("says the verdict in words when nothing is found", async () => {
    const nothing: MemoryDetail = {
      ...LIVE,
      found: false,
      value: null,
      verdict: "no_recorded_assertion",
      coverage: COVERAGE,
    };
    await openHistory("as_of=2026-01-01", nothing);
    expect(await screen.findByText("Nothing was recorded under this key at that time.")).toBeInTheDocument();
    expect(screen.getByText(COVERAGE.summary)).toBeInTheDocument();
  });

  it("is today's version list with no time chosen", async () => {
    await openHistory("memory=k", THEN);
    expect(await screen.findByText("tags +owner:new −owner:old")).toBeInTheDocument();
    expect(screen.queryByTestId("past-time-value")).toBeNull();
    expect(screen.getByLabelText("As recorded at")).toHaveValue("");
  });
});
