// What the confirm of a grant's renewal says: its title counts the sources the dry run
// listed, and its message names at most ten of them. Nothing is rendered.
import { describe, expect, it } from "vitest";
import { renewalMessage, renewTitle } from "./renewReaders";

const listed = (n: number, truncated: boolean) => ({
  renewals: Array.from({ length: n }, (_, i) => ({
    namespace: "col-plans",
    name: `src${i + 1}`,
    reader_count: 3,
    reader_count_after: 4,
  })),
  renewals_truncated: truncated,
  preview_sha256: "c".repeat(64),
});

describe("the confirm of a grant's renewal", () => {
  // Fails when the title reads one count while the message says more follow: the server
  // lists at most 200 sources and flags the rest.
  it("a truncated listing says its count is a floor", () => {
    expect(renewTitle(200, true)).toBe("Renew the acknowledgement of 200 or more sources?");
    expect(renewalMessage(listed(200, true))).toMatch(/src10: 3 → 4 readers and more$/);
    expect(renewTitle(200)).toBe("Renew the acknowledgement of 200 sources?");
    expect(renewTitle(1)).toBe("Renew the acknowledgement of 1 source?");
  });
});
