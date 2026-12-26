import { cleanup, render, screen } from "../test/rtl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { MemoryDetail, MyNamespaceEntry, WhoAmI } from "../api";
import { useStore } from "../lib/state";
import { resetNamespaceRoleCache } from "../lib/namespaceRole";
import { axeViolations } from "../test/axe";
import { MemoryInspector } from "./MemoryInspector";

// Each entity chip names its served type in brackets; a failed type read shows plain chips
// and says so, and a server that does not read types shows plain chips alone.

const LIVE: MemoryDetail = {
  found: true,
  memory_id: "01234567-89ab-4ccc-8ddd-eeeeeeeeeeee",
  value: "Acme renewed with Maria",
  memory_type: "semantic",
  confidence: 0.9,
  version: 3,
  pinned: false,
  created_at: "2026-09-18T09:00:00Z",
  updated_at: "2026-09-18T09:00:00Z",
  tags: [],
  status: "active",
  agent: "loom-ui",
  entities: ["acme", "maria"],
};
const UNREAD = "Entity types could not be read.";

vi.mock("./Toast", async (importOriginal) => ({
  ...(await importOriginal<typeof import("./Toast")>()),
  toast: vi.fn(),
  toastError: vi.fn(),
  ToastViewport: () => null,
}));

vi.mock("../api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../api")>();
  return {
    ...actual,
    getMemory: vi.fn(async () => LIVE),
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

const member: MyNamespaceEntry = {
  namespace: "team",
  role: "writer",
  status: "active",
  visibility: "private",
  description: "",
  joined_at: null,
  is_new: false,
};
const person: WhoAmI = {
  authenticated: true,
  subject: "o@example.com",
  org: "dev",
  roles: ["USER"],
  namespaces: ["team"],
};
const identity = { org: "dev", namespace: "team", agent: "loom-ui" };

async function open(detail: MemoryDetail) {
  vi.mocked(getMemory).mockResolvedValue(detail);
  render(<MemoryInspector identity={identity} memoryKey="accounts/acme" onClose={() => {}} onChanged={() => {}} />);
  await screen.findByText("Acme renewed with Maria");
}

describe("MemoryInspector entity types", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    resetNamespaceRoleCache();
    useStore.setState({
      authed: true,
      whoami: person,
      myNamespaces: [member],
      identity,
      inspectedMemoryKey: "accounts/acme",
    });
  });
  afterEach(() => {
    cleanup();
    useStore.setState({ whoami: null, myNamespaces: null, identity: null, inspectedMemoryKey: null });
  });

  it("asks for the types and names each typed entity's type", async () => {
    await open({ ...LIVE, entity_types: { acme: "account" } });
    expect(vi.mocked(getMemory).mock.calls[0]?.[2]).toMatchObject({ with_entity_types: true });
    const acme = screen.getByRole("link", { name: "Entity acme (account)" });
    expect(acme.textContent).toBe("acme (account)");
    expect(screen.getByRole("link", { name: "Entity maria" })).toBeInTheDocument();
    expect(screen.queryByText(UNREAD)).toBeNull();
    expect(await axeViolations(acme.closest("section") as HTMLElement)).toEqual([]);
  });

  it("says the types could not be read when the read failed", async () => {
    await open({ ...LIVE, entity_types: null });
    expect(screen.getByRole("link", { name: "Entity acme" })).toBeInTheDocument();
    const unread = screen.getByText(UNREAD);
    expect(unread).toHaveAttribute("role", "status");
    expect(await axeViolations(unread.closest("section") as HTMLElement)).toEqual([]);
  });

  it("shows plain chips and no line from a server that does not read types", async () => {
    await open({ ...LIVE, ignored_args: ["with_entity_types"] } as MemoryDetail);
    expect(screen.getByRole("link", { name: "Entity acme" })).toBeInTheDocument();
    expect(screen.queryByText(UNREAD)).toBeNull();
  });
});
