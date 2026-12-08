import { cleanup, render, screen, waitFor, within } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { MemoryDetail, MemoryHistoryEntry } from "../api";
import { useStore } from "../lib/state";
import { axeViolations } from "../test/axe";
import { MemoryInspector } from "./MemoryInspector";
import { RevisionCompare, versionInstant } from "./RevisionCompare";

// Two versions ticked in History are compared: each is read by its version with
// memory.get, each header names who wrote it, when, its source and the period it stood
// for, and the two texts are shown as a difference.

const V1 = "1893400000000000000";
const V2 = "1893488400000123456";
const V3 = "1893574800000000000";

const LIVE: MemoryDetail = {
  found: true,
  value: "ship on friday",
  memory_type: "semantic",
  confidence: 1,
  version: 3,
  pinned: false,
  created_at: "2029-12-30T10:00:00Z",
  updated_at: "2030-01-01T10:00:00Z",
  tags: [],
  status: "active",
  agent: "a",
};

const row = (version_text: string, value: unknown, patch: Partial<MemoryHistoryEntry> = {}): MemoryHistoryEntry => ({
  memory_id: "m-a",
  version: Number(version_text),
  version_text,
  value,
  content_sha256: `sha:${version_text}`,
  created_at: "2029-12-30T10:00:00Z",
  tombstoned_at: null,
  redacted_at: null,
  source_trace: "",
  confidence: 1,
  tags: [],
  ...patch,
});

const HISTORY = [
  row(V3, "ship on friday", {
    actor: "human:cy",
    source_class: "asserted",
    written_at: "2030-01-01T10:00:00Z",
    held_for: { start: "2030-01-01T10:00:00Z", end: null },
  }),
  row(V2, "ship on thursday", {
    actor: "agent:planner",
    source_class: "derived",
    source_trace: "run:42",
    written_at: "2029-12-31T10:00:00Z",
    held_for: { start: "2029-12-31T10:00:00Z", end: "2030-01-01T10:00:00Z" },
  }),
  row(V1, "ship on monday", {
    actor: "human:ana",
    source_class: "asserted",
    written_at: "2029-12-30T10:00:00Z",
    held_for: { start: "2029-12-30T10:00:00Z", end: "2029-12-31T10:00:00Z" },
  }),
];

/** memory.get of one version, as the server answers it. */
const at = (version: string | undefined): MemoryDetail => {
  const held = HISTORY.find((h) => h.version_text === version);
  if (!version || !held) return LIVE;
  return held.redacted_at
    ? { ...LIVE, found: false, value: null, verdict: "redacted" }
    : { ...LIVE, value: held.value, verdict: "value", actor: held.actor, recorded_at: held.written_at };
};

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
    getMemory: vi.fn(),
    memoryHistory: vi.fn(),
    memoryRelated: vi.fn(async () => ({ results: [] })),
    memoryLineage: vi.fn(async () => ({ steps: [] })),
    getProvenance: vi.fn(async () => ({ found: false })),
    listMemories: vi.fn(async () => ({ entries: [], total: 0 })),
    conflictKeys: vi.fn(async (): Promise<string[]> => []),
    listMine: vi.fn(async () => []),
  };
});
import { getMemory, memoryHistory } from "../api";

const identity = { org: "dev", namespace: "team", agent: "a" };

/** The versions the drawer read with memory.get and `version`, in call order. */
const versionsRead = () =>
  vi
    .mocked(getMemory)
    .mock.calls.map((call) => call[2]?.version)
    .filter(Boolean);

beforeEach(() => {
  vi.clearAllMocks();
  sessionStorage.clear();
  vi.mocked(getMemory).mockImplementation(async (_id, _key, opts) => at(opts?.version));
  vi.mocked(memoryHistory).mockImplementation(async (_id, _key, _limit, period) =>
    period?.until
      ? { rows: HISTORY.filter((h) => versionInstant(h.version_text ?? "0") <= (period.until ?? "")) }
      : { rows: HISTORY },
  );
  useStore.setState({ identity, inspectedMemoryKey: "k", inspectedCompare: null });
});
afterEach(() => {
  cleanup();
  useStore.setState({ whoami: null, myNamespaces: null, identity: null, inspectedMemoryKey: null });
});

const open = () =>
  render(<MemoryInspector identity={identity} memoryKey="k" onClose={() => {}} onChanged={() => {}} />);

describe("MemoryInspector compares two versions", () => {
  it("reads both ticked versions and shows their headers and the difference of their texts", async () => {
    open();
    await userEvent.click(await screen.findByRole("button", { name: /History/ }));
    await userEvent.click(await screen.findByRole("checkbox", { name: "Compare v1" }));
    // One tick compares nothing.
    expect(screen.queryByTestId("revision-compare")).toBeNull();
    expect(versionsRead()).toEqual([]);
    await userEvent.click(screen.getByRole("checkbox", { name: "Compare v2" }));
    const compare = await screen.findByTestId("revision-compare");
    expect(versionsRead().sort()).toEqual([V1, V2]);
    const [before, after] = within(compare)
      .getAllByTestId("revision-compare-header")
      .map((el) => el.textContent ?? "");
    for (const text of ["v1", "human:ana", "asserted", "held"]) expect(before).toContain(text);
    for (const text of ["v2", "agent:planner", "derived run:42", "held"]) expect(after).toContain(text);
    // The older version is the left side of the difference, whichever was ticked first.
    expect(compare).toHaveTextContent("ship on monday");
    expect(compare).toHaveTextContent("ship on thursday");
    expect(compare).not.toHaveTextContent("ship on friday");
    expect(await axeViolations(compare)).toEqual([]);
    // A third tick drops the oldest tick: v2 and v3 are compared.
    await userEvent.click(screen.getByRole("checkbox", { name: "Compare v3" }));
    await waitFor(() => expect(screen.getByTestId("revision-compare")).toHaveTextContent("ship on friday"));
    expect(screen.getByRole("checkbox", { name: "Compare v1" })).not.toBeChecked();
    expect(screen.getByTestId("revision-compare")).not.toHaveTextContent("ship on monday");
  });

  it("opens with the two versions a change list named, one of them outside the loaded history", async () => {
    // The drawer loads the two newest versions; the change's older version is not among them.
    vi.mocked(memoryHistory).mockImplementation(async (_id, _key, _limit, period) =>
      period?.until
        ? { rows: HISTORY.filter((h) => versionInstant(h.version_text ?? "0") <= (period.until ?? "")).slice(0, 1) }
        : { rows: HISTORY.slice(0, 2) },
    );
    useStore.setState({ inspectedCompare: { key: "k", versions: [V1, V3] } });
    open();
    // History opens on its own, with the comparison in it.
    const compare = await screen.findByTestId("revision-compare");
    expect(versionsRead().sort()).toEqual([V1, V3]);
    // The older version's row is read with a period that ends at its recorded time.
    const periods = vi.mocked(memoryHistory).mock.calls.map((call) => call[3]);
    expect(periods).toContainEqual({ until: versionInstant(V1) });
    expect(versionInstant(V2)).toBe("2030-01-01T09:00:00.000123Z");
    const [before, after] = within(compare)
      .getAllByTestId("revision-compare-header")
      .map((el) => el.textContent ?? "");
    expect(before).toContain("human:ana");
    expect(after).toContain("human:cy");
    expect(compare).toHaveTextContent("ship on monday");
    expect(compare).toHaveTextContent("ship on friday");
    expect(await screen.findByRole("checkbox", { name: "Compare v2" })).toBeChecked();
  });

  it("finds the version a judged retirement is stamped one above, both outside the loaded history", async () => {
    // A change of kind `retired` names the retired version and the retirement, one
    // stamp above it: both lie in the microsecond the history period ends at.
    const retirement = String(BigInt(V1) + 1n);
    const held = [
      ...HISTORY.slice(0, 2),
      row(retirement, "ship on monday", {
        actor: "agent:judge",
        source_class: "derived",
        written_at: "2030-01-05T10:00:00Z",
      }),
      HISTORY[2],
    ];
    vi.mocked(memoryHistory).mockImplementation(async (_id, _key, limit, period) =>
      period?.until
        ? { rows: held.filter((h) => versionInstant(h.version_text ?? "0") <= (period.until ?? "")).slice(0, limit) }
        : { rows: held.slice(0, 2) },
    );
    vi.mocked(getMemory).mockImplementation(async (_id, _key, opts) => {
      const found = held.find((h) => h.version_text === opts?.version);
      return found ? { ...LIVE, value: found.value, verdict: "value", actor: found.actor } : LIVE;
    });
    useStore.setState({ inspectedCompare: { key: "k", versions: [V1, retirement] } });
    open();
    const compare = await screen.findByTestId("revision-compare");
    const [before, after] = within(compare)
      .getAllByTestId("revision-compare-header")
      .map((el) => el.textContent ?? "");
    // The earlier side has its history row: its source and the period it stood for.
    for (const text of ["human:ana", "asserted", "held"]) expect(before).toContain(text);
    expect(after).toContain("agent:judge");
  });

  it("reads both versions again when a compared version is redacted", async () => {
    const props = { identity, memoryKey: "k", versions: [V1, V2] as [string, string], labelOf: () => null };
    const { rerender } = render(<RevisionCompare {...props} rows={HISTORY} />);
    expect(await screen.findByTestId("revision-compare")).toHaveTextContent("ship on monday");
    // A re-read of the list that changes no compared version reads neither again.
    rerender(<RevisionCompare {...props} rows={[...HISTORY]} />);
    expect(versionsRead().sort()).toEqual([V1, V2]);
    // The list is read again after v1 is redacted: its row carries the time.
    const redacted = HISTORY.map((h) =>
      h.version_text === V1 ? { ...h, value: null, redacted_at: "2030-01-02T00:00:00Z" } : h,
    );
    vi.mocked(getMemory).mockImplementation(async (_id, _key, opts) =>
      opts?.version === V1 ? { ...LIVE, found: false, value: null, verdict: "redacted" } : at(opts?.version),
    );
    rerender(<RevisionCompare {...props} rows={redacted} />);
    await waitFor(() =>
      expect(screen.getByTestId("revision-compare-marker")).toHaveTextContent("This version was redacted"),
    );
    const compare = screen.getByTestId("revision-compare");
    expect(compare).not.toHaveTextContent("ship on monday");
    expect(compare).toHaveTextContent("ship on thursday");
    expect(versionsRead().sort()).toEqual([V1, V1, V2, V2]);
  });

  it("shows why a version has no text in place of a difference", async () => {
    const redacted = HISTORY.map((h) =>
      h.version_text === V1 ? { ...h, value: null, redacted_at: "2030-01-02T00:00:00Z" } : h,
    );
    vi.mocked(memoryHistory).mockImplementation(async () => ({ rows: redacted }));
    vi.mocked(getMemory).mockImplementation(async (_id, _key, opts) =>
      opts?.version === V1 ? { ...LIVE, found: false, value: null, verdict: "redacted" } : at(opts?.version),
    );
    useStore.setState({ inspectedCompare: { key: "k", versions: [V1, V2] } });
    open();
    const compare = await screen.findByTestId("revision-compare");
    expect(within(compare).getByTestId("revision-compare-marker")).toHaveTextContent("This version was redacted");
    expect(compare).toHaveTextContent("ship on thursday");
    expect(compare).not.toHaveTextContent("ship on monday");
  });

  it("says so when a version cannot be read", async () => {
    vi.mocked(getMemory).mockImplementation(async (_id, _key, opts) => {
      if (opts?.version) throw new Error("boom");
      return LIVE;
    });
    useStore.setState({ inspectedCompare: { key: "k", versions: [V1, V2] } });
    open();
    expect(await screen.findByRole("alert")).toBeInTheDocument();
    expect(screen.queryByTestId("revision-compare")).toBeNull();
  });
});
