import { describe, expect, it } from "vitest";
import { DELETED_STAY_REFUSED, deleteRefusedText, deleteRefuses, restoreRefused } from "./deletedMemories";
import { ApiError } from "./errors";

// What a delete's confirm says of the text it removes, and which deleted rows and failed
// restores the dashboard knows a refusal stands behind.

describe("a memory's delete", () => {
  // Fails when a confirm promises a restore, or widens or narrows the refusal: memory.delete,
  // memory.clear and a delete through memory.apply refuse the text they remove for its
  // user in the namespace, and a later text that contains it.
  it("says the text is refused for good and whom that binds, of one memory or of several", () => {
    expect(deleteRefuses()).toBe(
      "Deleting it refuses its text for good: it cannot be restored, and a later memory for the same user in this namespace that contains this text is not saved.",
    );
    expect(deleteRefuses(3)).toBe(
      "Deleting them refuses their text for good: they cannot be restored, and a later memory for the same user in this namespace that contains one of these texts is not saved.",
    );
    expect(DELETED_STAY_REFUSED).toBe(
      "Deleting memories refuses their text for good: they cannot be restored, and a later memory for the same user in this namespace that contains one of these texts is not saved.",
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

  it("tells a restore a refused text stopped from any other failure", () => {
    const forgotten = new ApiError({
      status: 422,
      code: "VALIDATION_FAILED",
      message: "The value is refused by a previous deletion",
      detail: {
        code: "VALIDATION_FAILED",
        message: "The value is refused by a previous deletion",
        reason: "forgotten",
      },
    });
    expect(restoreRefused(forgotten)).toBe(true);
    // The blacklist's refusal, which a restore meets first, carries its pattern's reason in
    // the same field: a pattern whose reason is this word is no refused text.
    const message = "value matches blacklist pattern 'p-1' (scope=namespace, reason='forgotten')";
    const blacklisted = new ApiError({
      status: 422,
      code: "BLACKLISTED",
      message,
      detail: { code: "BLACKLISTED", message, scope: "namespace", pattern_id: "p-1", reason: "forgotten" },
    });
    expect(restoreRefused(blacklisted)).toBe(false);
    expect(restoreRefused(new Error("network down"))).toBe(false);
  });
});
