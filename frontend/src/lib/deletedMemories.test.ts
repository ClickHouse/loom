import { describe, expect, it } from "vitest";
import { deleteRefusedText, deleteRefuses, restoreRefused } from "./deletedMemories";
import { ApiError } from "./errors";

// What a delete's confirm says of the text it removes, and which deleted rows and failed
// restores the dashboard knows a refusal stands behind.

describe("a memory's delete", () => {
  // Fails when a confirm promises a restore: memory.delete, memory.clear and a delete
  // through memory.apply refuse the text they remove.
  it("says the text is refused from then on, of one memory or of several", () => {
    expect(deleteRefuses()).toBe(
      "Its text is refused in this namespace from then on: it cannot be restored or saved again.",
    );
    expect(deleteRefuses(3)).toBe(
      "Their text is refused in this namespace from then on: they cannot be restored or saved again.",
    );
  });

  it("reads a refusal from the trace of a deleted version alone", () => {
    expect(deleteRefusedText("memory.delete_version:3")).toBe(true);
    // A withdrawal, the decision cascade and an expiry refuse nothing; memory.delete leaves no trace.
    expect(deleteRefusedText("memory.withdraw_version:3")).toBe(false);
    expect(deleteRefusedText("decision_cascade:deleted")).toBe(false);
    expect(deleteRefusedText("")).toBe(false);
    expect(deleteRefusedText(undefined)).toBe(false);
  });

  it("tells a restore a refusal stopped from any other failure", () => {
    const refusal = (reason: string) =>
      new ApiError({ status: 422, code: "VALIDATION_FAILED", detail: { code: "VALIDATION_FAILED", reason } });
    expect(restoreRefused(refusal("forgotten"))).toBe(true);
    expect(restoreRefused(refusal("blacklisted"))).toBe(false);
    expect(restoreRefused(new Error("network down"))).toBe(false);
  });
});
