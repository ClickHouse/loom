import { beforeEach, describe, expect, it, vi } from "vitest";
import type { SearchHit } from "../api";

vi.mock("../api", () => ({
  listMemories: vi.fn(),
  storedToken: vi.fn(),
}));
import { listMemories, storedToken } from "../api";
import { readSearchPreview } from "./memoryListReads";

const identity = { org: "dev", namespace: "alice", agent: "loom-ui" };
const hit = { memory_key: "deploy_note", agent: "claude-desktop" } as SearchHit;
const row = (user_id: string) => ({ memory_key: "deploy_note", agent: "claude-desktop", user_id, session_id: "s1" });
const ABORT = new AbortController().signal;

describe("readSearchPreview for a hit that names no user or session", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.mocked(storedToken).mockReturnValue(`h.${btoa("{}")}.s`);
  });

  it("returns no preview when two writers share the key", async () => {
    vi.mocked(listMemories).mockResolvedValue({
      entries: [row("u1"), row("u2")],
      total: 2,
      truncated: false,
      namespace_version: "1",
    } as never);
    expect(await readSearchPreview(identity, hit, ABORT)).toBeNull();
  });

  it("returns the preview when one writer holds the key", async () => {
    vi.mocked(listMemories).mockResolvedValue({
      entries: [row("u1")],
      total: 1,
      truncated: false,
      namespace_version: "1",
    } as never);
    expect(await readSearchPreview(identity, hit, ABORT)).toMatchObject({ user_id: "u1" });
  });

  it("matches the row in the writer's namespace when it differs from the page's", async () => {
    vi.mocked(listMemories).mockResolvedValue({
      entries: [row("u1")],
      total: 1,
      truncated: false,
      namespace_version: "1",
    } as never);
    const named = { ...hit, namespace: "bob", user_id: "u1", session_id: "s1" } as SearchHit;
    expect(await readSearchPreview(identity, named, ABORT)).toMatchObject({ user_id: "u1" });
  });
});
