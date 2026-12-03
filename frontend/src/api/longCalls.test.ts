import { afterEach, describe, expect, it, vi } from "vitest";
import { LONG_CALL_MS } from "../api";
import { deleteCollection } from "./collections";
import { redactMemoryVersion } from "./memoryLifecycle";

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

// Both run a wait for the publishers of what they remove inside the call, which can
// outlast the 60 s default.
describe("calls that run long server-side", () => {
  it("get the long-call bound, not the 60 s default", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => Response.json({})),
    );
    const timeout = vi.spyOn(AbortSignal, "timeout");
    await deleteCollection("acme", "team");
    await redactMemoryVersion("acme", "m1", "1790000000000000001", "card number");
    const bounds = timeout.mock.calls.map(([ms]) => ms);
    expect(bounds.filter((ms) => ms === LONG_CALL_MS)).toHaveLength(2);
    expect(bounds).not.toContain(60_000);
  });
});
