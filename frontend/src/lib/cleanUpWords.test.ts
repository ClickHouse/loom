import { describe, expect, it } from "vitest";
import { lastServed, readsKept } from "./cleanUpWords";

// The days of Memories → Clean up. A day sent as `2026-11-03` is worded in CleanUp.test.tsx,
// where the clock is pinned.
describe("the clean-up page's days", () => {
  it("shows a value that is not a day as sent, where the formatter would throw", () => {
    expect(lastServed("not a day")).toBe("Last served not a day");
    expect(readsKept("2026-13-45")).toBe("This needs 90 days of kept reads. Loom has kept reads since 2026-13-45.");
  });
});
