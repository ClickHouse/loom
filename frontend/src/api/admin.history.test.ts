import { afterEach, describe, expect, it, vi } from "vitest";

const post = vi.hoisted(() => vi.fn(async () => ({ rows: [] })));
vi.mock("../api", async (importOriginal) => ({ ...(await importOriginal<typeof import("../api")>()), post }));
import { memoryHistory } from "./admin";

const id = { org: "acme", namespace: "team", agent: "*" };

afterEach(() => vi.clearAllMocks());

describe("memory history", () => {
  it("sends the proposal ID with the key and limit", async () => {
    const memoryId = "00000000-0000-0000-0000-000000000001";
    await memoryHistory(id, "candidate", 1, memoryId);
    expect(post).toHaveBeenCalledWith("/v1/memory.history", {
      ...id,
      memory_key: "candidate",
      memory_id: memoryId,
      limit: 1,
    });
  });

  it("keeps a key-wide history request when no ID is supplied", async () => {
    await memoryHistory(id, "candidate");
    expect(post).toHaveBeenCalledWith("/v1/memory.history", {
      ...id,
      memory_key: "candidate",
      limit: 10,
    });
  });
});
