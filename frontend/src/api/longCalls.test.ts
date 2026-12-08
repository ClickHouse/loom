import { afterEach, describe, expect, it, vi } from "vitest";
import { LONG_CALL_MS } from "../api";
import { removeCodeRepoAll } from "./code";
import { deleteCollection } from "./collections";
import { moveKnowledge, restoreKnowledge } from "./knowledge";
import { redactMemoryVersion } from "./memoryLifecycle";

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

// Each can run a wait for the publishers of what it removes inside the call, which can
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
    await restoreKnowledge({ org: "acme", namespace: "team" }, "s3://docs/a.pdf");
    await moveKnowledge({ org: "acme", namespace: "team" }, "other", ["s3://docs/a.pdf"]);
    await removeCodeRepoAll("acme", "code-w", "acme/w", ["code-w"]);
    const bounds = timeout.mock.calls.map(([ms]) => ms);
    expect(bounds.filter((ms) => ms === LONG_CALL_MS)).toHaveLength(5);
    expect(bounds).not.toContain(60_000);
  });
});
