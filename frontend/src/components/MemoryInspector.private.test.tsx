import { cleanup, render, screen, waitFor } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { MemoryDetail, MyNamespaceEntry, WhoAmI } from "../api";
import { useStore } from "../lib/state";
import { resetNamespaceRoleCache } from "../lib/namespaceRole";
import { MemoryInspector } from "./MemoryInspector";

// A private note in the drawer: read and written in the namespace that holds it, badged, and
// given to its team by its own button alone.

const NOTE: MemoryDetail = {
  found: true,
  value: "oat milk",
  memory_type: "semantic",
  confidence: 1,
  version: 3,
  pinned: false,
  created_at: "2026-09-18T09:00:00Z",
  tags: ["private-to:acme/app", "coffee"],
  status: "active",
  agent: "bot",
  user_id: "-",
  session_id: "-",
  private: true,
  private_to: "acme/app",
};

vi.mock("../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api")>()),
  getMemory: vi.fn(),
  moveToTeam: vi.fn(async () => ({ moved: true, memory_key: "coffee" })),
  conflictKeys: vi.fn(async (): Promise<string[]> => []),
  listMine: vi.fn(async () => []),
}));
import { getMemory, moveToTeam } from "../api";

const membership: MyNamespaceEntry = {
  namespace: "acme/app",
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
  namespaces: ["acme/app", "home"],
};
const team = { org: "dev", namespace: "acme/app", agent: "*" };
const home = { org: "dev", namespace: "home", agent: "bot", user_id: "-", session_id: "-" };

describe("MemoryInspector on a private note", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    resetNamespaceRoleCache();
    vi.mocked(getMemory).mockResolvedValue(NOTE);
    useStore.setState({
      authed: true,
      whoami: person,
      myNamespaces: [membership, { ...membership, namespace: "home", role: "admin" }],
      identity: { ...team, agent: "loom-ui" },
      inspectedMemoryKey: "coffee",
      view: "memories",
    });
  });
  afterEach(() => {
    cleanup();
    useStore.setState({ whoami: null, myNamespaces: null, identity: null, inspectedMemoryKey: null });
  });

  // Fails when a note can be copied, proposed or shared past the move's own words.
  it("no sharing actions on a private note", async () => {
    render(<MemoryInspector identity={home} verifyWriter memoryKey="coffee" onClose={() => {}} onChanged={() => {}} />);
    expect(await screen.findByText("Private")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Remove .*private-to/ })).toBeNull();
    await userEvent.click(screen.getByRole("button", { name: "More actions" }));
    expect(await screen.findByRole("menuitem", { name: "Rename" })).toBeInTheDocument();
    for (const name of [/Copy live/, /Propose/, /Share with/, /Stop sharing/])
      expect(screen.queryByRole("menuitem", { name })).toBeNull();
  });

  it("moves the note, then shows the team's memory", async () => {
    const onChanged = vi.fn();
    render(
      <MemoryInspector identity={home} verifyWriter memoryKey="coffee" onClose={() => {}} onChanged={onChanged} />,
    );
    await userEvent.click(await screen.findByRole("button", { name: "Move to acme/app…" }));
    await userEvent.click(await screen.findByRole("button", { name: "Move" }));
    await waitFor(() => expect(onChanged).toHaveBeenCalled());
    expect(moveToTeam).toHaveBeenCalledWith("dev", "acme/app", "coffee", undefined);
    expect(useStore.getState()).toMatchObject({
      inspectedMemoryKey: "coffee",
      inspectedAgent: "*",
      inspectedScope: { namespace: "acme/app" },
    });
  });

  it("does not offer the move to a viewer of the team", async () => {
    useStore.setState({
      myNamespaces: [
        { ...membership, role: "viewer" },
        { ...membership, namespace: "home", role: "admin" },
      ],
    });
    render(<MemoryInspector identity={home} verifyWriter memoryKey="coffee" onClose={() => {}} onChanged={() => {}} />);
    await userEvent.click(await screen.findByRole("button", { name: "Move to acme/app…" }));
    expect(screen.queryByRole("button", { name: "Move" })).toBeNull();
  });

  // Fails when a team's key that only the reader's note answers is edited or deleted in the team.
  it("opens a note the team's key answered in the namespace that holds it", async () => {
    vi.mocked(getMemory).mockResolvedValue({ ...NOTE, namespace: "home" });
    render(<MemoryInspector identity={team} memoryKey="coffee" onClose={() => {}} onChanged={() => {}} />);
    await waitFor(() =>
      expect(useStore.getState()).toMatchObject({
        inspectedMemoryKey: "coffee",
        inspectedAgent: "bot",
        inspectedScope: { namespace: "home", exact: true },
      }),
    );
    expect(screen.queryByText("oat milk")).toBeNull();
  });
});
