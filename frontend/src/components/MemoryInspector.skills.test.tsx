import { cleanup, render, screen } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { MemoryDetail } from "../api";
import { useStore } from "../lib/state";
import { MemoryInspector } from "./MemoryInspector";

// A procedural memory's drawer links to the Skills page; no other memory's does.

const detail = (memory_type: string): MemoryDetail => ({
  found: true,
  value: "Run the migration before the deploy.",
  memory_type,
  confidence: 1,
  version: 1,
  pinned: false,
  created_at: "2026-09-18T09:00:00Z",
  updated_at: "2026-09-18T09:00:00Z",
  tags: [],
  status: "active",
  agent: "a",
});

vi.mock("./Toast", () => ({ toast: vi.fn(), toastError: vi.fn(), ToastViewport: () => null }));

vi.mock("../api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../api")>();
  return {
    ...actual,
    getMemory: vi.fn(),
    memoryHistory: vi.fn(async () => ({ rows: [] })),
    memoryRelated: vi.fn(async () => ({ results: [] })),
    memoryLineage: vi.fn(async () => ({ steps: [] })),
    getProvenance: vi.fn(async () => ({ found: false })),
    listMemories: vi.fn(async () => ({ entries: [], total: 0 })),
    conflictKeys: vi.fn(async (): Promise<string[]> => []),
    listMine: vi.fn(async () => []),
  };
});
import { getMemory } from "../api";

const identity = { org: "dev", namespace: "team", agent: "*" };

describe("MemoryInspector and the Skills page", () => {
  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
    useStore.setState({ identity: null, inspectedMemoryKey: null, view: "memories" });
  });

  // Fails if the drawer of a procedure an agent saved offers no way to the page that lists
  // skills, or if the link leaves the app instead of opening the page here.
  it("links a procedural memory to the Skills page", async () => {
    vi.mocked(getMemory).mockResolvedValue(detail("procedural"));
    window.history.replaceState(null, "", "/memories");
    useStore.setState({ identity, inspectedMemoryKey: "k", view: "memories" });
    render(<MemoryInspector identity={identity} memoryKey="k" onClose={() => {}} onChanged={() => {}} />);
    const link = await screen.findByRole("link", { name: "See the skills this server holds" });
    expect(link.getAttribute("href")).toMatch(/^\/skills(\?|$)/);
    await userEvent.click(link);
    expect(useStore.getState().view).toBe("skills");
    expect(window.location.pathname).toBe("/skills");
  });

  it("offers no such link on a memory of another type", async () => {
    vi.mocked(getMemory).mockResolvedValue(detail("semantic"));
    useStore.setState({ identity, inspectedMemoryKey: "k", view: "memories" });
    render(<MemoryInspector identity={identity} memoryKey="k" onClose={() => {}} onChanged={() => {}} />);
    await screen.findAllByText("Run the migration before the deploy.");
    expect(screen.queryByRole("link", { name: "See the skills this server holds" })).toBeNull();
  });
});
